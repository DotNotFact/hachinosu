#!/usr/bin/env python3
"""Loop control state machine for autonomous agent loops (HN-07).

States (closed set):
  QUEUED -> RUNNING -> VERIFYING -> PASSED -> ACCEPTED
                         |  +-- fail --> REPAIR -> VERIFYING
                         +-- limit / no progress --> BLOCKED (needs human)
                         +-- policy violation ----> REJECTED (rollback)
                         +-- infrastructure error -> ERROR

Transition matrix:
  QUEUED    -> RUNNING
  RUNNING   -> VERIFYING | BLOCKED | REJECTED | ERROR
  VERIFYING -> PASSED | REPAIR | BLOCKED | REJECTED | ERROR
  PASSED    -> ACCEPTED
  REPAIR    -> VERIFYING
  ACCEPTED, BLOCKED, REJECTED, ERROR are terminal.

Default stop rules:
  - 3 attempts used (max_attempts=3) -> BLOCKED
  - same non-empty failure_signature twice in a row -> BLOCKED
  - same non-empty diff_sha256 repeated once -> BLOCKED
  - contract time or token limit exceeded -> BLOCKED
  - protected path changed -> REJECTED (caller rolls back)
  - missing tool or network after retries -> ERROR (not a model failure)
  - ACCEPTED for high/critical risk requires a human accepted_by

Persistence:
  <dir>/journal.jsonl  append-only JSONL, one state transition per line,
                        each with attempt, commit, diff_sha256,
                        failure_signature, status, reason and metadata
  <dir>/state.json     atomically replaced snapshot derived from the journal
  <dir>/LOCK           inter-process lock from tools/checkpoint.py

CLI:
  python tools\\loop_control.py init DIR [options]
  python tools\\loop_control.py record DIR --status STATE [options]
  python tools\\loop_control.py status DIR [options]
  python tools\\loop_control.py resume DIR [options]

Options (all commands): --contract FILE, --risk LEVEL, --max-attempts N,
  --max-same-failure-signature N, --max-diff-repeats N, --max-seconds N,
  --max-tokens N, --protected-path PATH, --json.
Record options: --commit C, --diff-sha256 H, --failure-signature S,
  --reason R, --seconds N, --tokens N, --changed-path PATH, --accepted-by WHO.

Exit codes:
  0  completed; loop is active or finished successfully
  1  transition refused by policy/rules or loop stopped in BLOCKED/REJECTED/ERROR
  2  input error, invalid contract, missing journal or corrupt journal (fail-closed)
"""
import argparse
import fnmatch
import importlib.util
import json
import math
import os
import re
import sys
from pathlib import Path

SCHEMA_VERSION = 1
JOURNAL_NAME = "journal.jsonl"
STATE_NAME = "state.json"
LOCK_NAME = "LOCK"

STATES = (
    "QUEUED", "RUNNING", "VERIFYING", "PASSED", "ACCEPTED",
    "REPAIR", "BLOCKED", "REJECTED", "ERROR",
)
TERMINAL_STATES = frozenset({"ACCEPTED", "BLOCKED", "REJECTED", "ERROR"})
HALTED_STATES = frozenset({"BLOCKED", "REJECTED", "ERROR"})
TRANSITIONS = {
    "QUEUED": ("RUNNING",),
    "RUNNING": ("VERIFYING", "BLOCKED", "REJECTED", "ERROR"),
    "VERIFYING": ("PASSED", "REPAIR", "BLOCKED", "REJECTED", "ERROR"),
    "PASSED": ("ACCEPTED",),
    "REPAIR": ("VERIFYING",),
    "ACCEPTED": (),
    "BLOCKED": (),
    "REJECTED": (),
    "ERROR": (),
}
RISK_LEVELS = ("low", "medium", "high", "critical")
HIGH_RISK = frozenset({"high", "critical"})
NON_HUMAN_ACTORS = frozenset({
    "auto", "agent", "model", "loop", "system", "bot", "llm", "ai",
})
REQUIRED_FIELDS = (
    "attempt", "commit", "diff_sha256", "failure_signature", "status", "reason",
)
DEFAULT_CONTRACT = {
    "risk": "low",
    "max_attempts": 3,
    "max_same_failure_signature": 2,
    "max_diff_repeats": 1,
    "max_seconds": None,
    "max_tokens": None,
    "protected_paths": [],
}
DEFAULT_REASONS = {
    "QUEUED": "queued",
    "RUNNING": "started",
    "VERIFYING": "verification started",
    "PASSED": "verification passed",
    "ACCEPTED": "accepted",
    "REPAIR": "verification failed",
    "BLOCKED": "blocked",
    "REJECTED": "rejected",
    "ERROR": "infrastructure error",
}
HASH_RE = re.compile(r"^[0-9a-f]{64}$")
EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_ERROR = 2


class LoopControlError(RuntimeError):
    """Invalid input, contract or journal (CLI exit 2)."""


class ContractError(LoopControlError):
    """Invalid loop contract (CLI exit 2)."""


class JournalError(LoopControlError):
    """Missing or corrupt journal/snapshot (CLI exit 2, fail-closed)."""


class TransitionRefused(RuntimeError):
    """Transition refused by policy or allowed-transition rules (CLI exit 1)."""


def _load_checkpoint():
    try:
        import checkpoint
    except ImportError:
        checkpoint = None
    if checkpoint is not None and hasattr(checkpoint, "Lock") and hasattr(
            checkpoint, "now"):
        return checkpoint
    path = Path(__file__).resolve().parent / "checkpoint.py"
    spec = importlib.util.spec_from_file_location(
        "_hachinosu_checkpoint", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load checkpoint module: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_CHECKPOINT = _load_checkpoint()
Lock = _CHECKPOINT.Lock


def now():
    """UTC timestamp in the same format as tools/checkpoint.py."""
    return _CHECKPOINT.now()


def _validate_text(value, name, limit=512):
    if not isinstance(value, str):
        raise LoopControlError(f"{name} must be a string")
    if len(value) > limit:
        raise LoopControlError(f"{name} is too long (max {limit})")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise LoopControlError(f"{name} contains control characters")
    return value.strip()


def validate_seconds(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LoopControlError("seconds must be a number")
    if not math.isfinite(value) or value < 0:
        raise LoopControlError("seconds must be a finite non-negative number")
    return value


def validate_tokens(value):
    if isinstance(value, bool) or not isinstance(value, int):
        raise LoopControlError("tokens must be an integer")
    if value < 0:
        raise LoopControlError("tokens must be non-negative")
    return value


def validate_diff_sha256(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise LoopControlError("diff_sha256 must be a string")
    value = value.strip().lower()
    if not value:
        return ""
    if not HASH_RE.fullmatch(value):
        raise LoopControlError(
            "diff_sha256 must be 64 lowercase hex characters or empty")
    return value


def validate_path(value, name="path"):
    if not isinstance(value, str) or not value or len(value) > 500:
        raise LoopControlError(f"invalid {name}: {value!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise LoopControlError(f"invalid {name}: {value!r}")
    if "\\" in value or ":" in value or value.startswith(("/", "~")):
        raise LoopControlError(f"unsafe {name}: {value!r}")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise LoopControlError(f"unsafe {name}: {value!r}")
    return value


def match_protected(changed, protected_paths):
    """Return the protected pattern matching changed path, or None."""
    for pattern in protected_paths:
        if changed == pattern:
            return pattern
        if changed.startswith(pattern + "/"):
            return pattern
        if fnmatch.fnmatchcase(changed, pattern):
            return pattern
    return None


def normalize_contract(contract=None):
    """Validate a loop contract and fill defaults.

    Keys: risk, max_attempts, max_same_failure_signature, max_diff_repeats,
    max_seconds, max_tokens, protected_paths. A nested "limits" object with
    attempts/seconds/wall_s/tokens is accepted as an alias.
    """
    if contract is None:
        contract = {}
    if not isinstance(contract, dict):
        raise ContractError("contract must be a JSON object")
    data = dict(contract)
    limits = data.get("limits", {})
    if limits is None:
        limits = {}
    if not isinstance(limits, dict):
        raise ContractError("contract.limits must be a JSON object")

    risk = data.get("risk", "low")
    if not isinstance(risk, str) or risk.lower() not in RISK_LEVELS:
        raise ContractError(f"invalid risk level: {risk!r}")
    risk = risk.lower()

    max_attempts = data.get(
        "max_attempts", limits.get("attempts", DEFAULT_CONTRACT["max_attempts"]))
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int):
        raise ContractError("max_attempts must be an integer")
    if not 1 <= max_attempts <= 1000:
        raise ContractError("max_attempts must be between 1 and 1000")

    max_signature = data.get(
        "max_same_failure_signature",
        DEFAULT_CONTRACT["max_same_failure_signature"])
    if isinstance(max_signature, bool) or not isinstance(max_signature, int):
        raise ContractError("max_same_failure_signature must be an integer")
    if not 1 <= max_signature <= 1000:
        raise ContractError(
            "max_same_failure_signature must be between 1 and 1000")

    max_diff = data.get(
        "max_diff_repeats", DEFAULT_CONTRACT["max_diff_repeats"])
    if isinstance(max_diff, bool) or not isinstance(max_diff, int):
        raise ContractError("max_diff_repeats must be an integer")
    if not 1 <= max_diff <= 1000:
        raise ContractError("max_diff_repeats must be between 1 and 1000")

    max_seconds = data.get(
        "max_seconds", limits.get("seconds", limits.get("wall_s")))
    if max_seconds is not None:
        try:
            max_seconds = validate_seconds(max_seconds)
        except LoopControlError as exc:
            raise ContractError(str(exc)) from exc
        if max_seconds <= 0:
            raise ContractError("max_seconds must be positive")

    max_tokens = data.get("max_tokens", limits.get("tokens"))
    if max_tokens is not None:
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int):
            raise ContractError("max_tokens must be an integer")
        if max_tokens < 0:
            raise ContractError("max_tokens must be non-negative")

    protected = data.get("protected_paths", [])
    if not isinstance(protected, list):
        raise ContractError("protected_paths must be a list of paths")
    protected_paths = []
    for entry in protected:
        try:
            path = validate_path(entry, "protected_path")
        except LoopControlError as exc:
            raise ContractError(str(exc)) from exc
        if path not in protected_paths:
            protected_paths.append(path)

    return {
        "risk": risk,
        "max_attempts": max_attempts,
        "max_same_failure_signature": max_signature,
        "max_diff_repeats": max_diff,
        "max_seconds": max_seconds,
        "max_tokens": max_tokens,
        "protected_paths": protected_paths,
    }


def expected_attempt(previous, target):
    """Attempt number for the next record (attempts start on RUNNING and after REPAIR)."""
    if previous["status"] == "QUEUED" and target == "RUNNING":
        return previous["attempt"] + 1
    if previous["status"] == "REPAIR" and target == "VERIFYING":
        return previous["attempt"] + 1
    return previous["attempt"]


def _with_detail(rule_reason, detail):
    detail = (detail or "").strip()
    if detail:
        return f"{rule_reason} ({detail})"
    return rule_reason


def decide_transition(records, requested, contract, *, diff_sha256="",
                       failure_signature="", changed_paths=(), accepted_by="",
                       seconds=0, tokens=0, reason=""):
    """Apply transition rules and stop conditions.

    Returns (actual_status, reason). Raises TransitionRefused when the
    transition itself is not allowed or a human-only acceptance is missing.
    """
    if not isinstance(requested, str) or requested not in STATES:
        raise LoopControlError(f"unknown status: {requested!r}")
    if requested == "QUEUED":
        raise LoopControlError("QUEUED is created by init, not by record")
    current = records[-1]["status"]
    if current in TERMINAL_STATES:
        raise TransitionRefused(f"loop already in terminal state {current}")
    if requested not in TRANSITIONS[current]:
        raise TransitionRefused(
            f"illegal transition {current} -> {requested}; "
            f"allowed: {list(TRANSITIONS[current])}")

    base_reason = (reason or "").strip() or DEFAULT_REASONS.get(
        requested, requested.lower())

    for changed in changed_paths:
        hit = match_protected(changed, contract["protected_paths"])
        if hit is not None:
            return "REJECTED", _with_detail(
                f"protected_path_violation: {changed} matches {hit}", reason)

    if requested in ("REJECTED", "ERROR", "BLOCKED"):
        return requested, base_reason

    if current == "QUEUED":
        return "RUNNING", base_reason

    if current == "REPAIR":
        return "VERIFYING", base_reason

    # current is RUNNING or VERIFYING: apply doom-loop and budget rules.
    if diff_sha256:
        prior = sum(1 for rec in records
                     if rec.get("diff_sha256") == diff_sha256)
        if prior >= contract["max_diff_repeats"]:
            return "BLOCKED", _with_detail(
                f"repeated_diff_sha256: {diff_sha256} repeat {prior}", reason)

    if requested == "REPAIR":
        if failure_signature:
            streak = 0
            failures = [rec for rec in records if rec["status"] == "REPAIR"]
            for rec in reversed(failures):
                if rec.get("failure_signature") == failure_signature:
                    streak += 1
                else:
                    break
            if streak + 1 >= contract["max_same_failure_signature"]:
                return "BLOCKED", _with_detail(
                    f"repeated_failure_signature: {failure_signature} "
                    f"{streak + 1} in a row", reason)
        current_attempt = records[-1]["attempt"]
        if current_attempt >= contract["max_attempts"]:
            return "BLOCKED", _with_detail(
                f"attempts_exhausted: {current_attempt}/"
                f"{contract['max_attempts']}", reason)

    total_seconds = sum(
        float(rec.get("seconds", 0) or 0) for rec in records) + float(seconds)
    if (contract["max_seconds"] is not None
            and total_seconds > contract["max_seconds"]):
        return "BLOCKED", _with_detail(
            f"time_limit_exceeded: {total_seconds} > "
            f"{contract['max_seconds']}", reason)

    total_tokens = sum(
        int(rec.get("tokens", 0) or 0) for rec in records) + int(tokens)
    if (contract["max_tokens"] is not None
            and total_tokens > contract["max_tokens"]):
        return "BLOCKED", _with_detail(
            f"token_limit_exceeded: {total_tokens} > "
            f"{contract['max_tokens']}", reason)

    if requested == "ACCEPTED":
        who = (accepted_by or "").strip()
        if contract["risk"] in HIGH_RISK:
            if not who:
                raise TransitionRefused(
                    "ACCEPTED for high/critical risk requires human "
                    "accepted_by")
            if who.lower() in NON_HUMAN_ACTORS:
                raise TransitionRefused(
                    "ACCEPTED for high/critical risk requires a human, "
                    f"got {who!r}")

    return requested, base_reason


def validate_record(obj, lineno=None):
    where = f"journal line {lineno}: " if lineno is not None else "journal: "
    if not isinstance(obj, dict):
        raise JournalError(f"{where}record must be a JSON object")
    schema = obj.get("schema")
    if isinstance(schema, bool) or schema != SCHEMA_VERSION:
        raise JournalError(f"{where}unsupported schema {schema!r}")
    for field in REQUIRED_FIELDS:
        if field not in obj:
            raise JournalError(f"{where}missing required field {field!r}")
    status = obj["status"]
    if status not in STATES:
        raise JournalError(f"{where}unknown status {status!r}")
    attempt = obj["attempt"]
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 0:
        raise JournalError(f"{where}invalid attempt {attempt!r}")
    if not isinstance(obj["commit"], str):
        raise JournalError(f"{where}invalid commit")
    diff = obj["diff_sha256"]
    if not isinstance(diff, str) or (diff and not HASH_RE.fullmatch(diff)):
        raise JournalError(f"{where}invalid diff_sha256")
    if not isinstance(obj["failure_signature"], str):
        raise JournalError(f"{where}invalid failure_signature")
    if not isinstance(obj["reason"], str):
        raise JournalError(f"{where}invalid reason")
    previous = obj.get("previous_status")
    if previous is not None and previous not in STATES:
        raise JournalError(f"{where}invalid previous_status {previous!r}")
    if "ts" in obj and not isinstance(obj["ts"], str):
        raise JournalError(f"{where}invalid ts")
    accepted_by = obj.get("accepted_by", "")
    if not isinstance(accepted_by, str):
        raise JournalError(f"{where}invalid accepted_by")
    changed_paths = obj.get("changed_paths", [])
    if not isinstance(changed_paths, list) or not all(
            isinstance(item, str) for item in changed_paths):
        raise JournalError(f"{where}invalid changed_paths")
    seconds = obj.get("seconds", 0)
    if (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
            or not math.isfinite(seconds) or seconds < 0):
        raise JournalError(f"{where}invalid seconds")
    tokens = obj.get("tokens", 0)
    if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0:
        raise JournalError(f"{where}invalid tokens")
    risk = obj.get("risk", "low")
    if risk not in RISK_LEVELS:
        raise JournalError(f"{where}invalid risk {risk!r}")
    normalized = dict(obj)
    normalized.setdefault("accepted_by", "")
    normalized.setdefault("changed_paths", [])
    normalized.setdefault("seconds", 0)
    normalized.setdefault("tokens", 0)
    normalized.setdefault("risk", "low")
    return normalized


def validate_sequence(records):
    if not records:
        raise JournalError("journal is empty")
    first = records[0]
    if first["status"] != "QUEUED":
        raise JournalError(
            f"first journal record must be QUEUED, got {first['status']}")
    if first["attempt"] != 0:
        raise JournalError(
            f"initial QUEUED record must have attempt 0, got {first['attempt']}")
    if first.get("previous_status") is not None:
        raise JournalError("initial QUEUED record must not have previous_status")
    previous = first
    for index, current in enumerate(records[1:], 2):
        if current.get("previous_status") not in (None, previous["status"]):
            raise JournalError(
                f"journal record {index}: previous_status "
                f"{current.get('previous_status')!r} does not match "
                f"{previous['status']}")
        allowed = TRANSITIONS[previous["status"]]
        if current["status"] not in allowed:
            raise JournalError(
                f"journal record {index}: illegal transition "
                f"{previous['status']} -> {current['status']}")
        expected = expected_attempt(previous, current["status"])
        if current["attempt"] != expected:
            raise JournalError(
                f"journal record {index}: expected attempt {expected}, "
                f"got {current['attempt']}")
        previous = current
    return records


def read_journal(path):
    path = Path(path)
    if not path.is_file():
        raise JournalError(f"journal not found: {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise JournalError(f"cannot read journal {path}: {exc}") from exc
    records = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            raise JournalError(f"journal line {lineno}: empty line")
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise JournalError(
                f"journal line {lineno}: invalid JSON: {exc}") from exc
        records.append(validate_record(obj, lineno))
    if not records:
        raise JournalError(f"journal is empty: {path}")
    validate_sequence(records)
    return records


def read_state_snapshot(path):
    path = Path(path)
    if not path.exists():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise JournalError(f"corrupt state snapshot {path}: {exc}") from exc
    if not isinstance(obj, dict) or obj.get("schema") != SCHEMA_VERSION:
        raise JournalError(f"corrupt state snapshot {path}: bad schema")
    if obj.get("status") not in STATES:
        raise JournalError(f"corrupt state snapshot {path}: bad status")
    count = obj.get("records")
    if isinstance(count, bool) or not isinstance(count, int):
        raise JournalError(f"corrupt state snapshot {path}: bad records count")
    return obj


def summarize(records, contract=None):
    contract = normalize_contract(contract)
    last = records[-1]
    return {
        "schema": SCHEMA_VERSION,
        "status": last["status"],
        "attempt": last["attempt"],
        "terminal": last["status"] in TERMINAL_STATES,
        "halted": last["status"] in HALTED_STATES,
        "rollback_required": last["status"] == "REJECTED",
        "records": len(records),
        "allowed_next": list(TRANSITIONS[last["status"]]),
        "last": last,
        "contract": contract,
    }


def _append_record(path, record):
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    with open(path, "a+b") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        if size > 0:
            handle.seek(size - 1)
            if handle.read(1) != b"\n":
                handle.seek(0, os.SEEK_END)
                handle.write(b"\n")
        handle.seek(0, os.SEEK_END)
        handle.write((line + "\n").encode("utf-8"))
        handle.flush()
        os.fsync(handle.fileno())


def _write_state(path, summary):
    tmp = path.with_name(path.name + ".tmp")
    payload = (json.dumps(summary, ensure_ascii=False, indent=1) + "\n").encode(
        "utf-8")
    with open(tmp, "wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


class LoopControl:
    """Persistent loop state machine backed by an append-only JSONL journal."""

    def __init__(self, directory, contract=None):
        if directory is None or (isinstance(directory, str)
                                  and not directory.strip()):
            raise LoopControlError("directory must be a non-empty path")
        try:
            self.dir = Path(directory)
        except TypeError as exc:
            raise LoopControlError(
                f"invalid directory: {directory!r}") from exc
        self.contract = normalize_contract(contract)

    @property
    def journal_path(self):
        return self.dir / JOURNAL_NAME

    @property
    def state_path(self):
        return self.dir / STATE_NAME

    @property
    def lock_path(self):
        return self.dir / LOCK_NAME

    def _queued_record(self):
        return self._make_record(None, "QUEUED", 0, reason="queued")

    def _make_record(self, previous_status, status, attempt, *, commit="",
                     diff_sha256="", failure_signature="", reason="",
                     seconds=0, tokens=0, changed_paths=(), accepted_by=""):
        return {
            "schema": SCHEMA_VERSION,
            "ts": now(),
            "previous_status": previous_status,
            "status": status,
            "attempt": attempt,
            "commit": commit,
            "diff_sha256": diff_sha256,
            "failure_signature": failure_signature,
            "reason": reason,
            "risk": self.contract["risk"],
            "accepted_by": accepted_by,
            "changed_paths": list(changed_paths),
            "seconds": seconds,
            "tokens": tokens,
        }

    def _write_state_locked(self, records):
        _write_state(self.state_path, summarize(records, self.contract))

    def _check_journal_path(self):
        if self.journal_path.exists() and not self.journal_path.is_file():
            raise JournalError(
                f"journal path is not a file: {self.journal_path}")

    def init(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        with Lock(self.lock_path):
            self._check_journal_path()
            if self.journal_path.exists():
                records = read_journal(self.journal_path)
                self._write_state_locked(records)
                return summarize(records, self.contract)
            record = self._queued_record()
            _append_record(self.journal_path, record)
            records = [record]
            self._write_state_locked(records)
            return summarize(records, self.contract)

    def status(self):
        if not self.journal_path.is_file():
            raise JournalError(f"journal not found: {self.journal_path}")
        with Lock(self.lock_path):
            records = read_journal(self.journal_path)
            read_state_snapshot(self.state_path)
            return summarize(records, self.contract)

    def resume(self):
        if not self.journal_path.is_file():
            raise JournalError(f"journal not found: {self.journal_path}")
        with Lock(self.lock_path):
            records = read_journal(self.journal_path)
            snapshot = read_state_snapshot(self.state_path)
            summary = summarize(records, self.contract)
            repaired = (
                snapshot is None
                or snapshot.get("status") != summary["status"]
                or snapshot.get("records") != summary["records"]
            )
            self._write_state_locked(records)
            summary["resumed"] = True
            summary["snapshot_repaired"] = repaired
            return summary

    def history(self):
        if not self.journal_path.is_file():
            raise JournalError(f"journal not found: {self.journal_path}")
        with Lock(self.lock_path):
            return read_journal(self.journal_path)

    def record(self, status, *, commit="", diff_sha256="", failure_signature="",
               reason="", seconds=0, tokens=0, changed_paths=(),
               accepted_by=""):
        if not isinstance(status, str) or status not in STATES:
            raise LoopControlError(f"unknown status: {status!r}")
        if status == "QUEUED":
            raise LoopControlError("QUEUED is created by init, not by record")
        commit = _validate_text(commit, "commit")
        diff_sha256 = validate_diff_sha256(diff_sha256)
        failure_signature = _validate_text(
            failure_signature, "failure_signature")
        reason = _validate_text(reason, "reason", limit=2000)
        seconds = validate_seconds(seconds)
        tokens = validate_tokens(tokens)
        if isinstance(changed_paths, str) or not isinstance(
                changed_paths, (list, tuple)):
            raise LoopControlError("changed_paths must be a list of paths")
        changed_paths = [
            validate_path(item, "changed path") for item in changed_paths]
        accepted_by = _validate_text(accepted_by, "accepted_by", limit=200)

        self.dir.mkdir(parents=True, exist_ok=True)
        with Lock(self.lock_path):
            self._check_journal_path()
            created = not self.journal_path.exists()
            if created:
                records = [self._queued_record()]
            else:
                records = read_journal(self.journal_path)
                read_state_snapshot(self.state_path)
            previous = records[-1]
            actual, actual_reason = decide_transition(
                records, status, self.contract, diff_sha256=diff_sha256,
                failure_signature=failure_signature,
                changed_paths=changed_paths, accepted_by=accepted_by,
                seconds=seconds, tokens=tokens, reason=reason)
            attempt = expected_attempt(previous, actual)
            record = self._make_record(
                previous["status"], actual, attempt, commit=commit,
                diff_sha256=diff_sha256,
                failure_signature=failure_signature, reason=actual_reason,
                seconds=seconds, tokens=tokens,
                changed_paths=changed_paths, accepted_by=accepted_by)
            if created:
                _append_record(self.journal_path, records[0])
            _append_record(self.journal_path, record)
            records.append(record)
            self._write_state_locked(records)
            return summarize(records, self.contract)


def _add_common_options(parser):
    parser.add_argument(
        "--contract", metavar="FILE",
        help="JSON contract: risk, max_attempts, "
             "max_same_failure_signature, max_diff_repeats, max_seconds, "
             "max_tokens, protected_paths (or limits.attempts/seconds/tokens)")
    parser.add_argument("--risk", choices=RISK_LEVELS, default=None)
    parser.add_argument("--max-attempts", type=int, default=None)
    parser.add_argument(
        "--max-same-failure-signature", type=int, default=None)
    parser.add_argument("--max-diff-repeats", type=int, default=None)
    parser.add_argument("--max-seconds", type=float, default=None)
    parser.add_argument("--max-tokens", type=int, default=None)
    parser.add_argument(
        "--protected-path", action="append", default=None,
        help="protected path or directory prefix (repeatable)")
    parser.add_argument("--json", action="store_true",
                        help="print machine-readable JSON")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="loop_control.py", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    _add_common_options(common)

    init_parser = sub.add_parser(
        "init", parents=[common],
        help="create the journal in QUEUED (idempotent)")
    init_parser.add_argument("directory")

    status_parser = sub.add_parser(
        "status", parents=[common], help="read and validate the journal")
    status_parser.add_argument("directory")

    resume_parser = sub.add_parser(
        "resume", parents=[common],
        help="read the journal, resync state.json and continue")
    resume_parser.add_argument("directory")

    record_parser = sub.add_parser(
        "record", parents=[common],
        help="record a state transition and apply loop control rules")
    record_parser.add_argument("directory")
    record_parser.add_argument("--status", dest="target", required=True,
                                choices=STATES)
    record_parser.add_argument("--commit", default="")
    record_parser.add_argument("--diff-sha256", default="")
    record_parser.add_argument("--failure-signature", default="")
    record_parser.add_argument("--reason", default="")
    record_parser.add_argument("--seconds", type=float, default=0)
    record_parser.add_argument("--tokens", type=int, default=0)
    record_parser.add_argument("--changed-path", action="append", default=[])
    record_parser.add_argument("--accepted-by", default="")
    return parser


def contract_from_args(args):
    contract = {}
    if args.contract:
        path = Path(args.contract)
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ContractError(f"cannot read contract {path}: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ContractError("contract file must contain a JSON object")
        contract = dict(loaded)
    if args.risk is not None:
        contract["risk"] = args.risk
    if args.max_attempts is not None:
        contract["max_attempts"] = args.max_attempts
    if args.max_same_failure_signature is not None:
        contract["max_same_failure_signature"] = (
            args.max_same_failure_signature)
    if args.max_diff_repeats is not None:
        contract["max_diff_repeats"] = args.max_diff_repeats
    if args.max_seconds is not None:
        contract["max_seconds"] = args.max_seconds
    if args.max_tokens is not None:
        contract["max_tokens"] = args.max_tokens
    if args.protected_path:
        existing = contract.get("protected_paths", [])
        if not isinstance(existing, list):
            raise ContractError("contract.protected_paths must be a list")
        contract["protected_paths"] = list(existing) + list(args.protected_path)
    return normalize_contract(contract)


def _emit_error(args, message, kind):
    if getattr(args, "json", False):
        print(json.dumps(
            {"ok": False, "error": message, "kind": kind}, ensure_ascii=False))
    else:
        print(f"loop-control failed: {message}", file=sys.stderr)


def _emit_result(args, result):
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
        return
    print(f"status: {result['status']}")
    print(f"attempt: {result['attempt']}")
    print(f"records: {result['records']}")
    print(f"reason: {result['last']['reason']}")
    print(f"allowed_next: {', '.join(result['allowed_next']) or '-'}")


def exit_code_for(result):
    return EXIT_REFUSED if result["status"] in HALTED_STATES else EXIT_OK


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        contract = contract_from_args(args)
        control = LoopControl(args.directory, contract)
        if args.command == "init":
            result = control.init()
        elif args.command == "status":
            result = control.status()
        elif args.command == "resume":
            result = control.resume()
        elif args.command == "record":
            result = control.record(
                args.target, commit=args.commit, diff_sha256=args.diff_sha256,
                failure_signature=args.failure_signature, reason=args.reason,
                seconds=args.seconds, tokens=args.tokens,
                changed_paths=args.changed_path, accepted_by=args.accepted_by)
        else:
            raise LoopControlError(f"unknown command: {args.command}")
    except TransitionRefused as exc:
        _emit_error(args, str(exc), "refused")
        return EXIT_REFUSED
    except LoopControlError as exc:
        _emit_error(args, str(exc), "error")
        return EXIT_ERROR
    except OSError as exc:
        _emit_error(args, f"{type(exc).__name__}: {exc}", "error")
        return EXIT_ERROR
    _emit_result(args, result)
    return exit_code_for(result)


if __name__ == "__main__":
    sys.exit(main())
