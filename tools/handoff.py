"""handoff.py - explicit context budgets and structured handoff.json (HN-12).

handoff.json schema (schema=1):
  schema, created_at, goal, status,
  done[], in_progress[], next[], decisions[], constraints[],
  exact_identifiers[], unverified[], files[],
  budgets{working_budget, hard_cap, output_reserve, compact_at},
  source_checkpoint (optional)

Budgets defaults: working_budget=32768, hard_cap=65536,
output_reserve=8192, compact_at=0.70.
Validation: 0 < working_budget <= hard_cap, output_reserve < working_budget,
0 < compact_at < 1. `files` and `source_checkpoint` are relative safe paths.

CLI:
  python tools/handoff.py write <file> --goal G [--status S] [--done ITEM]...
      [--in-progress ITEM]... [--next ITEM]... [--decisions ITEM]...
      [--constraints ITEM]... [--exact-identifiers ITEM]...
      [--unverified ITEM]... [--files PATH]... [--input FILE|-]
      [--working-budget N] [--hard-cap N] [--output-reserve N]
      [--compact-at X] [--source-checkpoint PATH] [--root DIR] [--json]
  python tools/handoff.py read <file> [--json]
  python tools/handoff.py validate <file> [--json]
  python tools/handoff.py summarize <file> [--json]
Exit: 0 ok, 1 invalid handoff, 2 input error.
"""
import argparse
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_BUDGETS = {
    "working_budget": 32768,
    "hard_cap": 65536,
    "output_reserve": 8192,
    "compact_at": 0.70,
}
BUDGET_FIELDS = ("working_budget", "hard_cap", "output_reserve", "compact_at")
LIST_FIELDS = (
    "done",
    "in_progress",
    "next",
    "decisions",
    "constraints",
    "exact_identifiers",
    "unverified",
    "files",
)
REQUIRED_FIELDS = (
    "schema",
    "created_at",
    "goal",
    "status",
    *LIST_FIELDS,
    "budgets",
)
OPTIONAL_FIELDS = ("source_checkpoint",)
ALLOWED_FIELDS = set(REQUIRED_FIELDS) | set(OPTIONAL_FIELDS)
MAX_PATH_LENGTH = 1000


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_timestamp(value):
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def validate_budgets(budgets=None):
    if budgets is None:
        budgets = {}
    if not isinstance(budgets, dict):
        raise ValueError("invalid budgets")
    if set(budgets) - set(BUDGET_FIELDS):
        raise ValueError("unknown budgets field")
    merged = dict(DEFAULT_BUDGETS)
    merged.update(budgets)
    working = merged["working_budget"]
    hard_cap = merged["hard_cap"]
    reserve = merged["output_reserve"]
    compact_at = merged["compact_at"]
    for name, value in (("working_budget", working), ("hard_cap", hard_cap),
                         ("output_reserve", reserve)):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"invalid budgets.{name}")
    if isinstance(compact_at, bool) or not isinstance(compact_at, (int, float)):
        raise ValueError("invalid budgets.compact_at")
    if not 0 < working <= hard_cap:
        raise ValueError("budgets must satisfy 0 < working_budget <= hard_cap")
    if not 0 <= reserve < working:
        raise ValueError("budgets must satisfy 0 <= output_reserve < working_budget")
    if not 0 < compact_at < 1:
        raise ValueError("budgets must satisfy 0 < compact_at < 1")
    return {
        "working_budget": working,
        "hard_cap": hard_cap,
        "output_reserve": reserve,
        "compact_at": float(compact_at),
    }


def safe_relative_path(value, name="path"):
    if not isinstance(value, str):
        raise ValueError(f"invalid {name}")
    if not value or value != value.strip() or len(value) > MAX_PATH_LENGTH:
        raise ValueError(f"invalid {name}")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(f"invalid {name}")
    if ":" in value or any(character in '<>"|?*' for character in value):
        raise ValueError(f"unsafe {name}")
    if value.startswith(("/", "\\")):
        raise ValueError(f"unsafe {name}")
    parts = re.split(r"[\\/]", value)
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"unsafe {name}")
    for part in parts:
        if part != part.rstrip(" ."):
            raise ValueError(f"unsafe {name}")
    return "/".join(parts)


def _validate_items(value, name):
    if not isinstance(value, list):
        raise ValueError(f"invalid {name}")
    result = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"invalid {name}")
        result.append(item)
    return result


def _validate_files(value):
    if not isinstance(value, list):
        raise ValueError("invalid files")
    return [safe_relative_path(item, "files") for item in value]


def validate_handoff(data):
    if not isinstance(data, dict):
        raise ValueError("expected handoff object")
    unknown = set(data) - ALLOWED_FIELDS
    if unknown:
        raise ValueError(f"unknown field: {sorted(unknown)[0]}")
    for name in REQUIRED_FIELDS:
        if name not in data:
            raise ValueError(f"missing field: {name}")
    schema = data["schema"]
    if type(schema) is not int or schema != 1:
        raise ValueError("unsupported handoff schema")
    created_at = data["created_at"]
    if not isinstance(created_at, str) or not created_at.strip() \
            or _parse_timestamp(created_at) is None:
        raise ValueError("invalid created_at")
    goal = data["goal"]
    if not isinstance(goal, str) or not goal.strip():
        raise ValueError("invalid goal")
    status = data["status"]
    if not isinstance(status, str) or not status.strip():
        raise ValueError("invalid status")
    result = {
        "schema": 1,
        "created_at": created_at.strip(),
        "goal": goal.strip(),
        "status": status.strip(),
    }
    for name in LIST_FIELDS:
        if name == "files":
            result[name] = _validate_files(data[name])
        else:
            result[name] = _validate_items(data[name], name)
    result["budgets"] = validate_budgets(data["budgets"])
    source = data.get("source_checkpoint")
    if source is not None:
        result["source_checkpoint"] = safe_relative_path(source, "source_checkpoint")
    return result


def make_handoff(data, now=None):
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("expected handoff object")
    raw = dict(data)
    raw.setdefault("schema", 1)
    raw.setdefault("created_at", now or now_iso())
    if "status" not in raw:
        raw["status"] = "in_progress"
    for name in LIST_FIELDS:
        if name not in raw:
            raw[name] = []
    if "budgets" not in raw:
        raw["budgets"] = {}
    return validate_handoff(raw)


def load_handoff(path):
    text = Path(path).read_text(encoding="utf-8-sig")
    data = json.loads(text)
    return validate_handoff(data)


def write_handoff(path, data, root=None, now=None):
    normalized = make_handoff(data, now=now)
    target = Path(path)
    if not target.is_absolute() and root is not None:
        target = Path(root) / target
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(normalized, ensure_ascii=False, indent=1) + "\n"
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            temporary.unlink()
    return normalized


def _markdown_items(items):
    if not items:
        return ["- (пусто)"]
    return [f"- {item}" for item in items]


def summarize_handoff(data):
    handoff = validate_handoff(data)
    budgets = handoff["budgets"]
    lines = [
        f"# Handoff: {handoff['goal']} · {handoff['created_at']}",
        "",
        f"**Status:** {handoff['status']}",
        "",
        "## Goal",
        handoff["goal"],
        "",
        "## Status",
        f"- {handoff['status']}",
        "",
        "## Done",
        *_markdown_items(handoff["done"]),
        "",
        "## In progress",
        *_markdown_items(handoff["in_progress"]),
        "",
        "## Next",
        *_markdown_items(handoff["next"]),
        "",
        "## Decisions",
        *_markdown_items(handoff["decisions"]),
        "",
        "## Constraints",
        *_markdown_items(handoff["constraints"]),
        "",
        "## Exact identifiers",
        *_markdown_items(handoff["exact_identifiers"]),
        "",
        "## Unverified (не проверено)",
        *_markdown_items(handoff["unverified"]),
        "",
        "## Files",
        *_markdown_items(handoff["files"]),
        "",
        "## Budgets",
        f"- working_budget: {budgets['working_budget']}",
        f"- hard_cap: {budgets['hard_cap']}",
        f"- output_reserve: {budgets['output_reserve']}",
        f"- compact_at: {budgets['compact_at']}",
    ]
    if "source_checkpoint" in handoff:
        lines.extend(["", "## Source checkpoint", f"- {handoff['source_checkpoint']}"])
    return "\n".join(lines) + "\n"


def _json_source(value):
    text = value.strip()
    if text.startswith("{") or text.startswith("["):
        return json.loads(text)
    path = Path(value)
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8-sig"))
    return json.loads(text)


def _display_target(output, root):
    path = Path(output)
    if not path.is_absolute() and root is not None:
        path = Path(root) / path
    return path.as_posix()


def _write_command(args):
    if args.input is not None:
        if args.input == "-":
            data = json.loads(sys.stdin.read())
        else:
            data = json.loads(Path(args.input).read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("expected handoff object")
        raw = dict(data)
    else:
        raw = {}
    for name, value in (("goal", args.goal), ("status", args.status),
                         ("created_at", args.created_at)):
        if value is not None:
            raw[name] = value
    lists = {
        "done": args.done,
        "in_progress": args.in_progress,
        "next": args.next,
        "decisions": args.decisions,
        "constraints": args.constraints,
        "exact_identifiers": args.exact_identifiers,
        "unverified": args.unverified,
        "files": args.files,
    }
    for name, value in lists.items():
        if value is not None:
            raw[name] = value
    if args.source_checkpoint is not None:
        raw["source_checkpoint"] = args.source_checkpoint
    budget_overrides = {}
    for name, value in (("working_budget", args.working_budget),
                         ("hard_cap", args.hard_cap),
                         ("output_reserve", args.output_reserve),
                         ("compact_at", args.compact_at)):
        if value is not None:
            budget_overrides[name] = value
    if args.budgets_json is not None:
        parsed = _json_source(args.budgets_json)
        if not isinstance(parsed, dict):
            raise ValueError("invalid budgets")
        raw["budgets"] = parsed
    if budget_overrides:
        current = raw.get("budgets")
        if current is None:
            current = {}
        if not isinstance(current, dict):
            raise ValueError("invalid budgets")
        merged = dict(current)
        merged.update(budget_overrides)
        raw["budgets"] = merged
    return write_handoff(args.output, raw, root=args.root)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    write = sub.add_parser("write")
    write.add_argument("output")
    write.add_argument("--input")
    write.add_argument("--root")
    write.add_argument("--goal")
    write.add_argument("--status")
    write.add_argument("--created-at")
    write.add_argument("--done", action="append")
    write.add_argument("--in-progress", dest="in_progress", action="append")
    write.add_argument("--next", action="append")
    write.add_argument("--decisions", action="append")
    write.add_argument("--constraints", action="append")
    write.add_argument("--exact-identifiers", dest="exact_identifiers", action="append")
    write.add_argument("--unverified", action="append")
    write.add_argument("--files", action="append")
    write.add_argument("--working-budget", type=int)
    write.add_argument("--hard-cap", type=int)
    write.add_argument("--output-reserve", type=int)
    write.add_argument("--compact-at", type=float)
    write.add_argument("--budgets-json")
    write.add_argument("--source-checkpoint")
    write.add_argument("--json", action="store_true")
    read = sub.add_parser("read")
    read.add_argument("path")
    read.add_argument("--json", action="store_true")
    validate = sub.add_parser("validate")
    validate.add_argument("path")
    validate.add_argument("--json", action="store_true")
    summarize = sub.add_parser("summarize")
    summarize.add_argument("path")
    summarize.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "write":
            result = _write_command(args)
            if args.json:
                print(json.dumps(result, ensure_ascii=False))
            else:
                print(f"handoff written: {_display_target(args.output, args.root)}")
        elif args.command == "read":
            handoff = load_handoff(args.path)
            if args.json:
                print(json.dumps(handoff, ensure_ascii=False))
            else:
                print(json.dumps(handoff, ensure_ascii=False, indent=1))
        elif args.command == "validate":
            handoff = load_handoff(args.path)
            if args.json:
                print(json.dumps({"valid": True, "path": args.path,
                                   "budgets": handoff["budgets"]}, ensure_ascii=False))
            else:
                print(f"valid: {args.path}")
        else:
            handoff = load_handoff(args.path)
            if args.json:
                print(json.dumps(handoff, ensure_ascii=False))
            else:
                sys.stdout.write(summarize_handoff(handoff))
    except (OSError, TypeError, json.JSONDecodeError, UnicodeError) as exc:
        print(f"handoff failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"handoff failed: ValueError: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
