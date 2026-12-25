"""Export skill eval cases to a stable JSONL golden set and check freshness.

CLI:
  python tools\\eval_golden.py write [--root DIR] [--output PATH]
  python tools\\eval_golden.py check [--root DIR] [--output PATH]
  python tools\\eval_golden.py stats [--root DIR]
"""
import argparse
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = Path("evals/golden/cases.jsonl")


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


def render(cases):
    return "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in cases)


def output_path(root, output):
    path = Path(output)
    if not path.is_absolute():
        path = Path(root) / path
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("write", "check", "stats"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--root", default=str(ROOT))
        if name != "stats":
            cmd.add_argument("--output", default=str(DEFAULT_OUTPUT))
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
        expected = render(cases)
        if args.command == "write":
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(path.name + ".tmp")
            temporary.write_text(expected, encoding="utf-8")
            temporary.replace(path)
            print(f"wrote {len(cases)} cases to {path}")
            return 0
        if not path.is_file():
            print(f"golden set missing: {path}", file=sys.stderr)
            return 1
        actual = path.read_text(encoding="utf-8")
        if actual != expected:
            print("golden set is out of date; run eval_golden.py write", file=sys.stderr)
            return 1
        print(f"in sync: {len(cases)} cases")
        return 0
    except (OSError, SyntaxError, ValueError) as exc:
        print(f"eval-golden failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
