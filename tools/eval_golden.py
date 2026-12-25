"""Export skill eval cases to a stable JSONL golden set and check freshness.

The golden set can be split into a visible set and a separate holdout set.
Splitting is deterministic: cases are ordered by skill directory name and
case number; either every Nth case (default 5) or explicit ids go to holdout.
`check` verifies both files together against the current skill evals.

CLI:
  python tools\\eval_golden.py write [--root DIR] [--output PATH]
        [--holdout-output PATH] [--holdout-every N | --holdout-ids ID[,ID...]]
  python tools\\eval_golden.py check [--root DIR] [--output PATH]
        [--holdout-output PATH] [--holdout-every N | --holdout-ids ID[,ID...]]
  python tools\\eval_golden.py stats [--root DIR]

Without holdout flags `write`/`check` behave exactly as before (all cases in
cases.jsonl). `check --holdout-output PATH` validates both files; without the
flag a sibling holdout.jsonl is validated when it exists.
"""
import argparse
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = Path("evals/golden/cases.jsonl")
DEFAULT_HOLDOUT_EVERY = 5


def _parse_cases():
    spec = importlib.util.spec_from_file_location("eval_run", ROOT / "tools" / "eval-run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.parse_cases


def build_cases(root=ROOT):
    root = Path(root)
    parse_cases = _parse_cases()
    cases = []
    skills_dir = root / "skills"
    if not skills_dir.is_dir():
        return cases
    for skill in sorted(skills_dir.iterdir()):
        evals = skill / "evals.md"
        if not skill.is_dir() or not evals.is_file():
            continue
        for case in parse_cases(evals.read_text(encoding="utf-8")):
            cases.append({
                "id": f"{skill.name}#{case['n']}",
                "source": evals.relative_to(root).as_posix(),
                "type": "skill",
                "title": case["title"],
                "prompt": case["prompt"],
                "expected": case["expected"],
                "fail": case["fail"],
            })
    return cases


def split_cases(cases, holdout_every=None, holdout_ids=None):
    """Deterministically split cases into (visible, holdout).

    With holdout_ids (iterable of ids) those exact cases go to holdout.
    Otherwise every holdout_every-th case (1-based position in the stable
    build_cases order) goes to holdout. With neither, holdout is empty.
    """
    rows = list(cases)
    if holdout_ids is not None and holdout_every is not None:
        raise ValueError("use either holdout_every or holdout_ids, not both")
    if holdout_ids is not None:
        wanted = {str(item) for item in holdout_ids}
        known = {row["id"] for row in rows}
        unknown = sorted(wanted - known)
        if unknown:
            raise ValueError("unknown holdout id(s): " + ", ".join(unknown))
        visible = [row for row in rows if row["id"] not in wanted]
        holdout = [row for row in rows if row["id"] in wanted]
        return visible, holdout
    if holdout_every is None:
        return rows, []
    if isinstance(holdout_every, bool) or not isinstance(holdout_every, int) or holdout_every < 1:
        raise ValueError("holdout_every must be a positive integer")
    visible = [row for index, row in enumerate(rows, 1) if index % holdout_every]
    holdout = [row for index, row in enumerate(rows, 1) if not index % holdout_every]
    return visible, holdout


def render(cases):
    return "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in cases)


def output_path(root, output):
    path = Path(output)
    if not path.is_absolute():
        path = Path(root) / path
    return path


def parse_holdout_ids(values):
    if values is None:
        return None
    ids = []
    for value in values:
        for part in str(value).split(","):
            item = part.strip()
            if not item:
                raise ValueError("--holdout-ids must not contain empty ids")
            ids.append(item)
    return ids


def load_jsonl(path):
    rows = []
    for lineno, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"{path}:{lineno}: invalid JSON: {exc}") from exc
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
            raise ValueError(f"{path}:{lineno}: row must be an object with string id")
        rows.append(row)
    return rows


def write_text_atomic(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def check_combined(cases, cases_path, holdout_path):
    """Return (ok, message) for the union of cases and holdout JSONL files."""
    visible_rows = load_jsonl(cases_path)
    holdout_rows = load_jsonl(holdout_path)
    seen = set()
    for row in visible_rows + holdout_rows:
        if row["id"] in seen:
            return False, f"duplicate case id in golden/holdout: {row['id']}"
        seen.add(row["id"])
    expected = {row["id"]: row for row in cases}
    actual = {row["id"]: row for row in visible_rows + holdout_rows}
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    changed = sorted(key for key in set(expected) & set(actual) if expected[key] != actual[key])
    if missing or extra or changed:
        details = []
        if missing:
            details.append("missing: " + ", ".join(missing[:10]))
        if extra:
            details.append("extra: " + ", ".join(extra[:10]))
        if changed:
            details.append("changed: " + ", ".join(changed[:10]))
        return False, "golden/holdout set is out of date (" + "; ".join(details) + ")"
    return True, (f"in sync: {len(cases)} cases "
                  f"({len(visible_rows)} visible + {len(holdout_rows)} holdout)")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("write", "check", "stats"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--root", default=str(ROOT))
        if name != "stats":
            cmd.add_argument("--output", default=str(DEFAULT_OUTPUT))
        if name in ("write", "check"):
            cmd.add_argument("--holdout-output", default=None)
            cmd.add_argument("--holdout-every", type=int, default=None)
            cmd.add_argument("--holdout-ids", action="append", default=None)
    args = parser.parse_args(argv)
    try:
        cases = build_cases(args.root)
        if args.command == "stats":
            by_skill = {}
            for row in cases:
                skill = row["id"].split("#", 1)[0]
                by_skill[skill] = by_skill.get(skill, 0) + 1
            print(json.dumps({"cases": len(cases), "skills": len(by_skill),
                               "by_skill": dict(sorted(by_skill.items()))}, ensure_ascii=False))
            return 0
        path = output_path(args.root, args.output)
        if args.command == "write":
            explicit_ids = parse_holdout_ids(args.holdout_ids)
            wants_holdout = (args.holdout_output is not None
                              or args.holdout_every is not None
                              or explicit_ids is not None)
            if wants_holdout:
                holdout_path = (output_path(args.root, args.holdout_output)
                                 if args.holdout_output is not None
                                 else path.parent / "holdout.jsonl")
                every = None if explicit_ids is not None else (
                    args.holdout_every if args.holdout_every is not None else DEFAULT_HOLDOUT_EVERY)
                visible, holdout = split_cases(cases, holdout_every=every, holdout_ids=explicit_ids)
                write_text_atomic(path, render(visible))
                write_text_atomic(holdout_path, render(holdout))
                print(f"wrote {len(visible)} cases to {path}")
                print(f"wrote {len(holdout)} holdout cases to {holdout_path}")
                return 0
            write_text_atomic(path, render(cases))
            print(f"wrote {len(cases)} cases to {path}")
            return 0
        if not path.is_file():
            print(f"golden set missing: {path}", file=sys.stderr)
            return 1
        holdout_path = None
        if args.holdout_output is not None:
            holdout_path = output_path(args.root, args.holdout_output)
            if not holdout_path.is_file():
                print(f"holdout set missing: {holdout_path}", file=sys.stderr)
                return 1
        else:
            sibling = path.parent / "holdout.jsonl"
            if sibling.is_file():
                holdout_path = sibling
        if holdout_path is None:
            if args.holdout_every is not None or args.holdout_ids is not None:
                print("holdout set missing: pass --holdout-output or create sibling holdout.jsonl",
                      file=sys.stderr)
                return 1
            actual = path.read_text(encoding="utf-8")
            if actual != render(cases):
                print("golden set is out of date; run eval_golden.py write", file=sys.stderr)
                return 1
            print(f"in sync: {len(cases)} cases")
            return 0
        if args.holdout_every is not None or args.holdout_ids is not None:
            explicit_ids = parse_holdout_ids(args.holdout_ids)
            every = None if explicit_ids is not None else (
                args.holdout_every if args.holdout_every is not None else DEFAULT_HOLDOUT_EVERY)
            expected_visible, expected_holdout = split_cases(
                cases, holdout_every=every, holdout_ids=explicit_ids)
            if (load_jsonl(path) != expected_visible
                    or load_jsonl(holdout_path) != expected_holdout):
                print("holdout split is out of date; run eval_golden.py write", file=sys.stderr)
                return 1
        ok, message = check_combined(cases, path, holdout_path)
        if not ok:
            print(message + "; run eval_golden.py write", file=sys.stderr)
            return 1
        print(message)
        return 0
    except (OSError, SyntaxError, ValueError) as exc:
        print(f"eval-golden failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
