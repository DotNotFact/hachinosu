"""Validate task contracts and evidence records, and run pinned, allowlisted unit tests.

task.json supports two shapes:
- compact contract (without "schema"): id, title, goal, acceptance (text),
  free_only, files, tests, test_sha256, budget;
- full contract ("schema": 1): id, goal, risk, data_class, base_commit, skill,
  allowed_paths, protected_paths, preconditions, acceptance, invariants,
  limits, compensation, human_approval.

evidence.json: task_id, attempt, contract_sha256, base_commit, diff_sha256,
checks[{id, cmd, exit, duration_ms, log_sha256}], gate_findings, artifacts, verdict.

CLI:
  python tools\\task_gate.py validate <file|->
  python tools\\task_gate.py evidence <file|->          (alias: validate-evidence)
  python tools\\task_gate.py run <file> [--root DIR] [--evidence FILE]
Exit: 0 valid / gate ok, 1 invalid fixture / gate fail, 2 input error.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SKILL_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
ITEM_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TEST_PATH = re.compile(r"^tests/test_[a-z0-9_]+\.py$")
HASH = re.compile(r"^[0-9a-f]{64}$")
COMMIT = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
FORBIDDEN = {".git", ".env", "local", "state", "inbox", "projects"}
SECRET_PARTS = {
    ".ssh", ".aws", ".gnupg", "secrets", "credentials",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
}
SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore")
TASK_FIELDS = (
    "schema", "id", "goal", "risk", "data_class", "base_commit", "skill",
    "allowed_paths", "protected_paths", "preconditions", "acceptance",
    "invariants", "limits", "compensation", "human_approval",
)
EVIDENCE_FIELDS = (
    "task_id", "attempt", "contract_sha256", "base_commit", "diff_sha256",
    "checks", "gate_findings", "artifacts", "verdict",
)
RISK_LEVELS = {"low", "medium", "high", "critical"}
DATA_CLASSES = {"public", "internal", "private", "confidential", "restricted", "sensitive"}
EVIDENCE_VERDICTS = {"pass", "fail", "insufficient_evidence", "blocked", "rejected", "error"}
LIMIT_RANGES = {
    "attempts": (1, 20),
    "wall_s": (1, 604800),
    "input_tokens": (1, 100000000),
    "output_tokens": (1, 100000000),
}


def _text(value, name, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"invalid {name}")
    return value.strip()


def _integer(value, name, low, high):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"invalid {name}")
    return value


def _hash(value, name):
    if not isinstance(value, str) or not HASH.fullmatch(value):
        raise ValueError(f"invalid {name}")
    return value


def _commit(value, name="base_commit"):
    if not isinstance(value, str) or not COMMIT.fullmatch(value):
        raise ValueError(f"invalid {name}")
    return value


def _identifier(value, pattern, name):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(f"invalid {name}")
    return value


def _zero_usd(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != 0:
        raise ValueError("paid execution is forbidden")


def _forbid_paid(contract):
    if "paid" in contract and contract["paid"] is not False:
        raise ValueError("paid execution is forbidden")
    if "usd" in contract:
        _zero_usd(contract["usd"])
    budget = contract.get("budget")
    if isinstance(budget, dict) and "usd" in budget:
        _zero_usd(budget["usd"])
    limits = contract.get("limits")
    if isinstance(limits, dict) and "usd" in limits:
        _zero_usd(limits["usd"])


def _path(value, name, allow_glob=False, scope=True):
    if not isinstance(value, str) or not value or len(value) > 500:
        raise ValueError(f"invalid {name}")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError(f"invalid {name}")
    if "\\" in value or ":" in value or value.startswith(("/", "~")):
        raise ValueError(f"invalid {name}")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"unsafe {name}")
    if allow_glob:
        if any(char in parts[0] for char in "*?["):
            raise ValueError(f"unsafe {name}")
    elif any(char in value for char in "*?[]"):
        raise ValueError(f"invalid {name}")
    for part in parts:
        lowered = part.lower()
        if (lowered == ".git" or lowered.startswith(".env") or lowered in SECRET_PARTS
                or lowered.endswith(SECRET_SUFFIXES)):
            raise ValueError(f"unsafe {name}")
        if scope and lowered in FORBIDDEN:
            raise ValueError(f"unsafe {name}")
    path = Path("/".join(parts))
    if path.is_absolute() or path.anchor or path.root or path.drive:
        raise ValueError(f"unsafe {name}")
    return "/".join(parts)


def _path_list(value, name, minimum, maximum, allow_glob):
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise ValueError(f"invalid {name}s")
    paths = [_path(item, name, allow_glob=allow_glob) for item in value]
    if len(set(paths)) != len(paths):
        raise ValueError(f"invalid {name}s")
    return paths


def _argv(value, name):
    if not isinstance(value, list) or not 1 <= len(value) <= 64:
        raise ValueError(f"invalid {name}")
    result = []
    for item in value:
        if (not isinstance(item, str) or not item.strip() or len(item) > 1000
                or any(ord(char) < 32 for char in item)):
            raise ValueError(f"invalid {name}")
        result.append(item)
    return result


def _text_list(value, name, minimum, maximum, limit=500):
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise ValueError(f"invalid {name}")
    result = []
    for item in value:
        if not isinstance(item, str) or not item.strip() or len(item) > limit:
            raise ValueError(f"invalid {name}")
        result.append(item.strip())
    return result


def _preconditions(value):
    if not isinstance(value, list) or len(value) > 64:
        raise ValueError("invalid preconditions")
    result = []
    for item in value:
        if not isinstance(item, dict) or set(item) != {"cmd", "expect_exit"}:
            raise ValueError("invalid precondition")
        result.append({
            "cmd": _argv(item["cmd"], "precondition cmd"),
            "expect_exit": _integer(item["expect_exit"], "expect_exit", 0, 255),
        })
    return result


def _acceptance(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 64:
        raise ValueError("invalid acceptance")
    result = []
    seen = set()
    for item in value:
        if not isinstance(item, dict) or set(item) != {"id", "cmd", "expect_exit", "timeout_s"}:
            raise ValueError("invalid acceptance item")
        ident = _identifier(item["id"], ITEM_ID, "acceptance id")
        if ident in seen:
            raise ValueError("duplicate acceptance id")
        seen.add(ident)
        result.append({
            "id": ident,
            "cmd": _argv(item["cmd"], "acceptance cmd"),
            "expect_exit": _integer(item["expect_exit"], "expect_exit", 0, 255),
            "timeout_s": _integer(item["timeout_s"], "timeout_s", 1, 86400),
        })
    return result


def _limits(value):
    if not isinstance(value, dict) or set(value) != set(LIMIT_RANGES):
        raise ValueError("invalid limits")
    return {name: _integer(value[name], name, low, high)
            for name, (low, high) in LIMIT_RANGES.items()}


def _validate_full(contract):
    missing = [field for field in TASK_FIELDS if field not in contract]
    if missing:
        raise ValueError(f"missing field: {missing[0]}")
    unknown = [field for field in contract if field not in TASK_FIELDS]
    if unknown:
        raise ValueError(f"unknown field: {unknown[0]}")
    _integer(contract["schema"], "schema", 1, 1)
    ident = _identifier(contract["id"], TASK_ID, "id")
    goal = _text(contract["goal"], "goal", 500)
    risk = contract["risk"]
    if not isinstance(risk, str) or risk not in RISK_LEVELS:
        raise ValueError("invalid risk")
    data_class = contract["data_class"]
    if not isinstance(data_class, str) or data_class not in DATA_CLASSES:
        raise ValueError("invalid data_class")
    base_commit = _commit(contract["base_commit"])
    skill = _identifier(contract["skill"], SKILL_NAME, "skill")
    allowed_paths = _path_list(contract["allowed_paths"], "allowed_path", 1, 64, True)
    protected_paths = _path_list(contract["protected_paths"], "protected_path", 0, 64, True)
    preconditions = _preconditions(contract["preconditions"])
    acceptance = _acceptance(contract["acceptance"])
    invariants = _text_list(contract["invariants"], "invariants", 0, 64, 500)
    limits = _limits(contract["limits"])
    compensation = _text_list(contract["compensation"], "compensation", 0, 64, 500)
    human_approval = _text_list(contract["human_approval"], "human_approval", 0, 64, 500)
    return {
        "schema": 1,
        "id": ident,
        "goal": goal,
        "risk": risk,
        "data_class": data_class,
        "base_commit": base_commit,
        "skill": skill,
        "allowed_paths": allowed_paths,
        "protected_paths": protected_paths,
        "preconditions": preconditions,
        "acceptance": acceptance,
        "invariants": invariants,
        "limits": limits,
        "compensation": compensation,
        "human_approval": human_approval,
    }


def validate(contract):
    if not isinstance(contract, dict):
        raise ValueError("contract must be an object")
    _forbid_paid(contract)
    if "schema" in contract:
        if isinstance(contract["schema"], bool) or contract["schema"] != 1:
            raise ValueError("invalid schema")
        return _validate_full(contract)
    if not isinstance(contract.get("id"), str) or not ID.fullmatch(contract["id"]):
        raise ValueError("invalid id")
    _text(contract.get("title"), "title", 120)
    _text(contract.get("goal"), "goal", 500)
    _text(contract.get("acceptance"), "acceptance", 500)
    if contract.get("free_only") is not True:
        raise ValueError("free_only is required")
    budget = contract.get("budget")
    if not isinstance(budget, dict) or not isinstance(budget.get("seconds"), int) \
            or isinstance(budget.get("seconds"), bool) or not 10 <= budget["seconds"] <= 600:
        raise ValueError("invalid seconds budget")
    if not isinstance(budget.get("tokens"), int) or isinstance(budget.get("tokens"), bool) \
            or not 0 <= budget["tokens"] <= 100000:
        raise ValueError("invalid token budget")
    if isinstance(budget.get("usd"), bool) or not isinstance(budget.get("usd"), (int, float)) \
            or budget["usd"] != 0 or ("paid" in contract and contract.get("paid") is not False):
        raise ValueError("paid execution is forbidden")
    files = contract.get("files")
    if not isinstance(files, list) or not 1 <= len(files) <= 8 \
            or any(not isinstance(name, str) for name in files):
        raise ValueError("invalid files")
    files = [_path(name, "file") for name in files]
    if len(set(files)) != len(files):
        raise ValueError("invalid files")
    tests = contract.get("tests")
    if not isinstance(tests, list) or not 1 <= len(tests) <= 4 \
            or any(not isinstance(name, str) for name in tests):
        raise ValueError("invalid tests")
    tests = [_path(name, "test") for name in tests]
    if len(set(tests)) != len(tests) or any(not TEST_PATH.fullmatch(name) for name in tests) \
            or not set(tests) <= set(files):
        raise ValueError("tests must be pinned files in scope")
    hashes = contract.get("test_sha256")
    if not isinstance(hashes, dict) or set(hashes) != set(tests):
        raise ValueError("test hashes required")
    if any(not isinstance(hashes[name], str) or not HASH.fullmatch(hashes[name]) for name in tests):
        raise ValueError("invalid test hash")
    return {"id": contract["id"], "files": files, "tests": tests, "test_sha256": hashes,
            "budget": {"seconds": budget["seconds"], "tokens": budget["tokens"], "usd": 0}}


def validate_evidence(evidence):
    if not isinstance(evidence, dict):
        raise ValueError("evidence must be an object")
    missing = [field for field in EVIDENCE_FIELDS if field not in evidence]
    if missing:
        raise ValueError(f"missing field: {missing[0]}")
    unknown = [field for field in evidence if field not in EVIDENCE_FIELDS]
    if unknown:
        raise ValueError(f"unknown field: {unknown[0]}")
    task_id = _identifier(evidence["task_id"], TASK_ID, "task_id")
    attempt = _integer(evidence["attempt"], "attempt", 1, 1000000)
    contract_sha256 = _hash(evidence["contract_sha256"], "contract_sha256")
    base_commit = _commit(evidence["base_commit"])
    diff_sha256 = _hash(evidence["diff_sha256"], "diff_sha256")
    checks = evidence["checks"]
    if not isinstance(checks, list) or len(checks) > 256:
        raise ValueError("invalid checks")
    normalized_checks = []
    seen = set()
    for item in checks:
        if not isinstance(item, dict) \
                or set(item) != {"id", "cmd", "exit", "duration_ms", "log_sha256"}:
            raise ValueError("invalid check")
        ident = _identifier(item["id"], ITEM_ID, "check id")
        if ident in seen:
            raise ValueError("duplicate check id")
        seen.add(ident)
        normalized_checks.append({
            "id": ident,
            "cmd": _argv(item["cmd"], "check cmd"),
            "exit": _integer(item["exit"], "exit", 0, 4294967295),
            "duration_ms": _integer(item["duration_ms"], "duration_ms", 0, 86400000),
            "log_sha256": _hash(item["log_sha256"], "log_sha256"),
        })
    gate_findings = _text_list(evidence["gate_findings"], "gate_findings", 0, 64, 1000)
    artifacts = evidence["artifacts"]
    if not isinstance(artifacts, list) or len(artifacts) > 64:
        raise ValueError("invalid artifacts")
    normalized_artifacts = [_path(item, "artifact", scope=False) for item in artifacts]
    if len(set(normalized_artifacts)) != len(normalized_artifacts):
        raise ValueError("invalid artifacts")
    verdict = evidence["verdict"]
    if not isinstance(verdict, str) or verdict not in EVIDENCE_VERDICTS:
        raise ValueError("invalid verdict")
    return {
        "task_id": task_id,
        "attempt": attempt,
        "contract_sha256": contract_sha256,
        "base_commit": base_commit,
        "diff_sha256": diff_sha256,
        "checks": normalized_checks,
        "gate_findings": gate_findings,
        "artifacts": normalized_artifacts,
        "verdict": verdict,
    }


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _output_text(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _run_one(root, name, timeout, expected_hash):
    path = root / name
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise ValueError("missing test") from exc
    if resolved != path or not path.is_file() or path.stat().st_size > 2_000_000:
        raise ValueError("untrusted test")
    if _digest(path) != expected_hash:
        raise ValueError("test hash mismatch")
    started = time.monotonic()
    hide = ({"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
            if os.name == "nt" else {})
    try:
        proc = subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests",
                               "-p", path.name, "-v"], cwd=root, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=timeout,
                              check=False, **hide)
        output = (proc.stdout or "") + (proc.stderr or "")
        result = {"test": name, "exit_code": proc.returncode,
                  "output_sha256": hashlib.sha256(output.encode()).hexdigest(),
                  "elapsed_ms": round((time.monotonic() - started) * 1000)}
    except subprocess.TimeoutExpired as exc:
        output = _output_text(exc.stdout) + _output_text(exc.stderr)
        result = {"test": name, "exit_code": None, "error": "TimeoutExpired",
                  "output_sha256": hashlib.sha256(output.encode()).hexdigest(),
                  "elapsed_ms": round((time.monotonic() - started) * 1000)}
    try:
        resolved_after = path.resolve(strict=True)
    except OSError as exc:
        raise ValueError("missing test") from exc
    if resolved_after != path or not path.is_file() or _digest(path) != expected_hash:
        raise ValueError("test hash mismatch")
    return result


def run_tests(contract, root=".", evidence=None):
    checked = validate(contract)
    if "tests" not in checked or "test_sha256" not in checked or "budget" not in checked:
        raise ValueError("run requires pinned tests")
    root = Path(root).resolve()
    if not root.is_dir():
        raise ValueError("missing root")
    deadline = time.monotonic() + checked["budget"]["seconds"]
    rows = []
    for name in checked["tests"]:
        remaining = max(1, int(deadline - time.monotonic()))
        rows.append(_run_one(root, name, remaining, checked["test_sha256"][name]))
        if time.monotonic() >= deadline:
            break
    gate = "ok" if len(rows) == len(checked["tests"]) and all(row["exit_code"] == 0 for row in rows) else "fail"
    record = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "task": checked["id"],
              "gate": gate, "free_only": True, "tests": rows}
    if evidence is not None:
        evidence = Path(evidence)
        if not evidence.is_absolute():
            evidence = root / evidence
        evidence.parent.mkdir(parents=True, exist_ok=True)
        with evidence.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    return record


def _load_json(source):
    if source == "-":
        stream = getattr(sys.stdin, "buffer", None)
        text = stream.read().decode("utf-8-sig") if stream is not None else sys.stdin.read()
    else:
        text = Path(source).read_text(encoding="utf-8-sig")
    return json.loads(text)


def _emit_json(value):
    print(json.dumps(value, ensure_ascii=False))


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8")
            except (OSError, ValueError) as exc:
                print(f"task_gate: stream reconfigure failed: {type(exc).__name__}: {exc}",
                      file=sys.stderr)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    validate_command = sub.add_parser("validate")
    validate_command.add_argument("contract")
    validate_command.add_argument("--root", default=".")
    evidence_command = sub.add_parser("evidence")
    evidence_command.add_argument("evidence")
    alias_command = sub.add_parser("validate-evidence")
    alias_command.add_argument("evidence")
    run_command = sub.add_parser("run")
    run_command.add_argument("contract")
    run_command.add_argument("--root", default=".")
    run_command.add_argument("--evidence", default="state/tasks/perpetual/task-gate.jsonl")
    args = parser.parse_args(argv)
    source = args.contract if args.command in ("validate", "run") else args.evidence
    try:
        payload = _load_json(source)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        print(f"task gate failed: {type(exc).__name__}", file=sys.stderr)
        return 2
    try:
        if args.command == "validate":
            result = validate(payload)
            code = 0
        elif args.command in ("evidence", "validate-evidence"):
            result = validate_evidence(payload)
            code = 0
        else:
            result = run_tests(payload, args.root, args.evidence)
            code = 0 if result["gate"] == "ok" else 1
    except (KeyError, TypeError, ValueError) as exc:
        if args.command == "run":
            print(f"task gate failed: {type(exc).__name__}", file=sys.stderr)
            return 2
        _emit_json({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        print(f"task gate failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    _emit_json(result)
    return code


if __name__ == "__main__":
    sys.exit(main())
