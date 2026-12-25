"""event_log.py - append-only JSONL журнал событий запусков с редакцией секретов.

Одна строка - одно событие. Обязательные поля: ts (ISO UTC), event
(закрытый набор), run_id, status. Опциональные: step, model, tokens_in,
tokens_out, cache_read_tokens, cache_write_tokens, usd, latency_ms, skill,
skill_sha256, error.

Неизвестная цена не подменяется нулём: usd остаётся null или отсутствует.
Секреты (почты, токены, ключи, Authorization, пути <диск>:\\Users\\<user>)
редактируются до записи: append_event всегда вызывает redact.

Использование:
    python tools\\event_log.py append <path> --event JSON
    python tools\\event_log.py validate <path> [--json]
    python tools\\event_log.py show <path> [--limit N] [--json]
Коды выхода: 0 успех, 1 ошибка данных/валидации, 2 ошибка ввода.
"""

import argparse
import importlib.util
import json
import math
import os
import re
import sys
from pathlib import Path

EVENT_TYPES = ("run_start", "step", "model_call", "tool_call", "gate", "run_end")
STATUSES = ("ok", "fail", "error", "skip")
REQUIRED_FIELDS = ("ts", "event", "run_id", "status")
OPTIONAL_FIELDS = (
    "step", "model", "tokens_in", "tokens_out", "cache_read_tokens",
    "cache_write_tokens", "usd", "latency_ms", "skill", "skill_sha256", "error",
)
TOKEN_FIELDS = ("tokens_in", "tokens_out", "cache_read_tokens", "cache_write_tokens")
TEXT_FIELDS = ("step", "model", "skill", "error")
REDACTED = "[REDACTED]"
REDACTED_USER = "<redacted>"
LOCK_SUFFIX = ".lock"

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)$")
HASH_RE = re.compile(r"^[0-9a-f]{64}$")

SENSITIVE_KEYS = frozenset({
    "api_key", "apikey", "token", "secret", "password", "authorization",
})
SENSITIVE_PARTS = ("api_key", "apikey", "token", "secret", "password", "authorization")

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
GITHUB_PAT_RE = re.compile(r"\bgithub_pat_[A-Za-z0-9_]+")
GITHUB_TOKEN_RE = re.compile(r"\bgh[pousr]_[A-Za-z0-9_]+")
SK_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])sk-[A-Za-z0-9_-]+")
WINDOWS_USER_RE = re.compile(r"(?i)([A-Za-z]:[\\/]+users[\\/]+)([^\\/\r\n\"'<>|:]+)")
INLINE_SECRET_RE = re.compile(
    r"(?i)\b(api_key|token|secret|password|authorization)(\s*[:=]\s*)(?:bearer\s+)?[^\s,;&\"']+"
)


def _load_checkpoint():
    try:
        import checkpoint
    except ImportError:
        checkpoint = None
    if checkpoint is not None and hasattr(checkpoint, "Lock"):
        return checkpoint
    path = Path(__file__).resolve().parent / "checkpoint.py"
    spec = importlib.util.spec_from_file_location("_hachinosu_checkpoint", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load checkpoint module: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_CHECKPOINT = _load_checkpoint()
Lock = _CHECKPOINT.Lock


def _sensitive_key(key):
    if not isinstance(key, str):
        return False
    lower = key.strip().lower().replace("-", "_")
    if lower in SENSITIVE_KEYS:
        return True
    return any(
        lower.startswith(name + "_") or lower.endswith("_" + name)
        for name in SENSITIVE_PARTS
    )


def _redact_text(text):
    text = INLINE_SECRET_RE.sub(
        lambda match: match.group(1) + match.group(2) + REDACTED, text)
    text = BEARER_RE.sub("Bearer " + REDACTED, text)
    text = GITHUB_PAT_RE.sub(REDACTED, text)
    text = GITHUB_TOKEN_RE.sub(REDACTED, text)
    text = SK_TOKEN_RE.sub(REDACTED, text)
    text = EMAIL_RE.sub(REDACTED, text)
    text = WINDOWS_USER_RE.sub(
        lambda match: match.group(1) + REDACTED_USER, text)
    return text


def redact(value):
    """Recursively redact secrets from strings, lists, tuples and dicts.

    Non-string scalars are returned unchanged; sensitive dict keys have
    their whole value replaced with [REDACTED].
    """
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact(item) for item in value)
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            clean_key = _redact_text(key) if isinstance(key, str) else key
            if _sensitive_key(key):
                result[clean_key] = REDACTED
            else:
                result[clean_key] = redact(item)
        return result
    return value


def validate_event(event):
    """Validate one event against the closed schema.

    Raises ValueError with a readable reason; returns the event unchanged.
    Optional usd stays absent/null when unknown - it is never coerced to 0.
    """
    if not isinstance(event, dict):
        raise ValueError("event must be an object")
    missing = [field for field in REQUIRED_FIELDS if field not in event]
    if missing:
        raise ValueError(f"missing required field: {missing[0]}")
    if not isinstance(event["ts"], str) or not TS_RE.fullmatch(event["ts"]):
        raise ValueError("ts must be an ISO UTC timestamp, e.g. 2026-12-25T12:00:00Z")
    if not isinstance(event["event"], str) or event["event"] not in EVENT_TYPES:
        raise ValueError(f"event must be one of {list(EVENT_TYPES)}")
    if not isinstance(event["run_id"], str) or not event["run_id"].strip():
        raise ValueError("run_id must be a non-empty string")
    if not isinstance(event["status"], str) or event["status"] not in STATUSES:
        raise ValueError(f"status must be one of {list(STATUSES)}")
    for field in TEXT_FIELDS:
        if field in event and not isinstance(event[field], str):
            raise ValueError(f"{field} must be a string")
    for field in TOKEN_FIELDS:
        if field in event:
            value = event[field]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field} must be an integer >= 0")
    if "usd" in event and event["usd"] is not None:
        value = event["usd"]
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value < 0):
            raise ValueError("usd must be a non-negative number or null")
    if "latency_ms" in event:
        value = event["latency_ms"]
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value < 0):
            raise ValueError("latency_ms must be a non-negative number")
    if "skill_sha256" in event:
        value = event["skill_sha256"]
        if not isinstance(value, str) or not HASH_RE.fullmatch(value):
            raise ValueError("skill_sha256 must be 64 lowercase hex characters")
    return event


def append_event(path, event):
    """Redact, validate and append one event as a JSONL line with fsync."""
    if not isinstance(event, dict):
        raise ValueError("event must be an object")
    payload = validate_event(redact(event))
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(payload, ensure_ascii=False)
    with Lock(path.with_name(path.name + LOCK_SUFFIX)):
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    return payload


def read_events(path):
    """Read all events; a malformed line raises ValueError with its line number."""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"event log not found: {path}")
    text = path.read_text(encoding="utf-8")
    events = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            raise ValueError(f"{path}:{lineno}: empty line")
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{lineno}: invalid JSON ({exc.msg})") from exc
        try:
            events.append(validate_event(obj))
        except ValueError as exc:
            raise ValueError(f"{path}:{lineno}: {exc}") from exc
    return events


def validate_file(path):
    """Validate every line without stopping; returns a JSON-ready report."""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"event log not found: {path}")
    events = 0
    errors = []
    text = path.read_text(encoding="utf-8")
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            errors.append(f"{path}:{lineno}: empty line")
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            errors.append(f"{path}:{lineno}: invalid JSON ({exc.msg})")
            continue
        try:
            validate_event(obj)
        except ValueError as exc:
            errors.append(f"{path}:{lineno}: {exc}")
            continue
        events += 1
    return {"ok": not errors, "path": str(path), "events": events, "errors": errors}


def _format_event(event):
    parts = [event["ts"], event["event"], event["status"], event["run_id"]]
    for field in ("step", "model", "skill"):
        if field in event:
            parts.append(f"{field}={event[field]}")
    if "tokens_in" in event or "tokens_out" in event:
        parts.append(f"tokens={event.get('tokens_in', '?')}/{event.get('tokens_out', '?')}")
    if "cache_read_tokens" in event or "cache_write_tokens" in event:
        parts.append(
            f"cache={event.get('cache_read_tokens', '?')}/{event.get('cache_write_tokens', '?')}")
    if "usd" in event:
        parts.append(f"usd={'unknown' if event['usd'] is None else event['usd']}")
    if "latency_ms" in event:
        parts.append(f"latency_ms={event['latency_ms']}")
    if "error" in event:
        parts.append(f"error={event['error']}")
    return " ".join(parts)


def _build_parser():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command")
    append = sub.add_parser("append", help="append one JSON event")
    append.add_argument("path")
    append.add_argument("--event", required=True)
    validate = sub.add_parser("validate", help="validate all events in the log")
    validate.add_argument("path")
    validate.add_argument("--json", action="store_true")
    show = sub.add_parser("show", help="show events (last N with --limit)")
    show.add_argument("path")
    show.add_argument("--limit", type=int, default=None)
    show.add_argument("--json", action="store_true")
    return parser


def main(argv=None):
    argv = sys.argv if argv is None else list(argv)
    parser = _build_parser()
    if len(argv) <= 1:
        parser.print_help()
        return 2
    args = parser.parse_args(argv[1:])
    try:
        if args.command == "append":
            try:
                event = json.loads(args.event)
            except json.JSONDecodeError as exc:
                print(f"error: invalid --event JSON: {exc.msg}", file=sys.stderr)
                return 2
            if not isinstance(event, dict):
                print("error: --event must be a JSON object", file=sys.stderr)
                return 2
            stored = append_event(args.path, event)
            print(json.dumps(stored, ensure_ascii=False))
            return 0
        if args.command == "validate":
            report = validate_file(args.path)
            if args.json:
                print(json.dumps(report, ensure_ascii=False))
            else:
                for message in report["errors"]:
                    print("FAIL: " + message)
                print(f"event-log: events={report['events']}, errors={len(report['errors'])}")
            return 0 if report["ok"] else 1
        if args.command == "show":
            if args.limit is not None and args.limit < 1:
                print("error: --limit must be >= 1", file=sys.stderr)
                return 2
            events = read_events(args.path)
            if args.limit is not None:
                events = events[-args.limit:]
            if args.json:
                print(json.dumps(events, ensure_ascii=False))
            else:
                for event in events:
                    print(_format_event(event))
            return 0
        parser.print_help()
        return 2
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
