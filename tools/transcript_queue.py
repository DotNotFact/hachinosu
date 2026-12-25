"""Build an idempotent, timestamped claim queue from local transcript Markdown."""
import argparse
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

_TOOLS = str(Path(__file__).resolve().parent)
if _TOOLS not in sys.path:
    sys.path.insert(0, _TOOLS)

import task_gate

TIME = re.compile(r"^\s*`?\[(\d{1,3}:\d{2}(?::\d{2})?)\]`?\s*(.*)$")
DEFAULT_OUTPUT = Path("state/tasks/perpetual/transcript-claims.jsonl")


def _clean(value):
    return "".join(char for char in str(value) if char.isprintable()).strip()


def _identifier(source, line, timecode, text):
    raw = f"{source}:{line}:{timecode}:{text}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:20]


def iter_claims(path, source=None):
    path = Path(path)
    source = source or path.name
    current = None
    with path.open(encoding="utf-8-sig", errors="replace") as handle:
        for number, line in enumerate(handle, 1):
            match = TIME.match(line.rstrip("\r\n"))
            if match:
                if current is not None:
                    yield current
                timecode, text = match.group(1), _clean(match.group(2))
                current = {"source": source, "line": number, "timecode": timecode, "text": text}
            elif current is not None and line.strip() and not line.lstrip().startswith(("#", "|")):
                continuation = _clean(line)
                if continuation and len(current["text"]) < 500:
                    current["text"] = (current["text"] + " " + continuation)[:500]
    if current is not None:
        yield current


def _claims(path, source):
    for claim in iter_claims(path, source):
        text = _clean(claim["text"])
        if not text:
            continue
        claim["text"] = text[:500]
        claim["id"] = _identifier(claim["source"], claim["line"], claim["timecode"], claim["text"])
        claim["status"] = "needs_review"
        claim["tags"] = ["transcript"]
        yield claim


def read_queue(path):
    path = Path(path)
    if not path.exists():
        return []
    rows = []
    with path.open(encoding="utf-8-sig", errors="replace") as handle:
        for line in handle:
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                raise ValueError("invalid queue row")
            rows.append(row)
    return rows


def _source_files(base, sources):
    if sources:
        files = []
        for name in sources:
            relative = Path(name)
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError("source outside transcript root")
            files.append(base / relative)
        return files
    return sorted(base.rglob("*.md"))


def _write_rows(output, rows):
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.name + f".{os.getpid()}.tmp")
    temporary.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    os.replace(temporary, output)


def build_queue(root, output=DEFAULT_OUTPUT, sources=None):
    root = Path(root).resolve()
    base = root / "inbox" / "transcribers" / "md"
    if not base.is_dir():
        raise ValueError("transcript root missing")
    output = Path(output)
    if not output.is_absolute():
        output = root / output
    existing = {row["id"]: row for row in read_queue(output)}
    before = dict(existing)
    for path in _source_files(base, sources):
        resolved = path.resolve(strict=True)
        try:
            relative = resolved.relative_to(base.resolve())
        except ValueError as exc:
            raise ValueError("source outside transcript root") from exc
        if resolved != path or not resolved.is_file() or resolved.stat().st_size > 5_000_000:
            raise ValueError("untrusted transcript source")
        for claim in _claims(resolved, relative.as_posix()):
            existing.setdefault(claim["id"], claim)
    rows = sorted(existing.values(), key=lambda row: (row["source"], row["line"], row["id"]))
    if rows != list(before.values()):
        _write_rows(output, rows)
    return {"claims": len(rows), "new": len(set(existing) - set(before)), "output": str(output)}


def next_claim(queue=DEFAULT_OUTPUT, root=None, require_contract=False):
    queue = Path(queue)
    if root is not None and not queue.is_absolute():
        queue = Path(root) / queue
    for row in read_queue(queue):
        if row.get("status") == "needs_review" and (not require_contract or row.get("contract")):
            return row
    return None


def update_status(queue, claim_id, status, gate):
    rows = read_queue(queue)
    found = False
    for row in rows:
        if row["id"] == claim_id:
            row["status"] = status
            row["gate"] = gate
            found = True
    if not found:
        raise ValueError("claim not found")
    _write_rows(queue, rows)


def run_bounded(root, queue=DEFAULT_OUTPUT, rounds=1, seconds=300, require_contract=False):
    if not isinstance(rounds, int) or isinstance(rounds, bool) or not 1 <= rounds <= 20:
        raise ValueError("invalid rounds")
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or not 10 <= seconds <= 3600:
        raise ValueError("invalid seconds")
    root = Path(root).resolve()
    queue = Path(queue)
    if not queue.is_absolute():
        queue = root / queue
    deadline = time.monotonic() + seconds
    records = []
    for _ in range(rounds):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        claim = next_claim(queue, require_contract=require_contract)
        if claim is None:
            records.append({"gate": "blocked", "reason": "no_claims"})
            break
        if not claim.get("contract"):
            records.append({"claim_id": claim["id"], "gate": "blocked", "reason": "no_contract"})
            break
        relative = Path(claim["contract"])
        if (relative.is_absolute() or relative.anchor or relative.root or relative.drive
                or ":" in str(relative) or str(relative).startswith(("/", "\\"))
                or ".." in relative.parts):
            raise ValueError("contract outside root")
        contract_path = root / relative
        resolved = contract_path.resolve(strict=True)
        if (resolved != contract_path or root not in resolved.parents
                or not contract_path.is_file() or contract_path.stat().st_size > 2_000_000):
            raise ValueError("untrusted contract")
        contract = json.loads(contract_path.read_text(encoding="utf-8-sig"))
        task_gate.validate(contract)
        if contract.get("claim_id") != claim["id"]:
            raise ValueError("contract claim mismatch")
        contract = dict(contract)
        contract["budget"] = dict(contract["budget"])
        contract["budget"]["seconds"] = min(contract["budget"]["seconds"], max(10, int(remaining)))
        record = task_gate.run_tests(contract, root, "state/tasks/perpetual/task-gate.jsonl")
        status = "done" if record["gate"] == "ok" else "blocked"
        update_status(queue, claim["id"], status, record["gate"])
        records.append({"claim_id": claim["id"], "gate": record["gate"], "status": status})
        if record["gate"] != "ok":
            break
    return {"rounds": len(records), "records": records,
            "gate": "ok" if records and all(row["gate"] == "ok" for row in records) else "blocked"}


def main(argv=None):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build")
    build.add_argument("--root", default=".")
    build.add_argument("--output", default=str(DEFAULT_OUTPUT))
    build.add_argument("--source", action="append", default=[])
    next_parser = sub.add_parser("next")
    next_parser.add_argument("--root", default=".")
    next_parser.add_argument("--queue", default=str(DEFAULT_OUTPUT))
    next_parser.add_argument("--require-contract", action="store_true")
    run_parser = sub.add_parser("run")
    run_parser.add_argument("--root", default=".")
    run_parser.add_argument("--queue", default=str(DEFAULT_OUTPUT))
    run_parser.add_argument("--rounds", type=int, default=1)
    run_parser.add_argument("--seconds", type=float, default=300)
    run_parser.add_argument("--require-contract", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            result = build_queue(args.root, args.output, args.source)
        elif args.command == "next":
            result = next_claim(args.queue, args.root, args.require_contract)
        else:
            result = run_bounded(args.root, args.queue, args.rounds, args.seconds, args.require_contract)
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        print(f"transcript queue failed: {type(exc).__name__}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    if args.command == "run" and result.get("gate") != "ok":
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
