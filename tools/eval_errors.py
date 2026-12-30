"""Error-analysis helper: collect non-pass eval results.

Reads evals\\coding-agent\\results\\**\\*.json, selects non-pass records
(gate / exit / timed_out / rubric.verdict) and prints a Markdown table or
JSONL (--jsonl), limited by --limit (default 20). Source files are only read,
never modified.

CLI:
  python tools\\eval_errors.py [--results-dir DIR] [--limit N] [--jsonl]
Exit: 0 report printed (including when no result files exist), 2 input error.
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "evals" / "coding-agent" / "results"
DEFAULT_LIMIT = 20
PASS_GATES = {"ok", "skip", "pass"}


def _rubric_fields(record):
    rubric = record.get("rubric")
    if isinstance(rubric, dict):
        return rubric.get("verdict"), rubric.get("reason")
    return None, None


def failure_reasons(record):
    """List why a result record is not a pass; empty list means pass."""
    if not isinstance(record, dict):
        return ["invalid record"]
    reasons = []
    gate = record.get("gate")
    if gate is not None and gate not in PASS_GATES:
        reasons.append(f"gate={gate}")
    exit_code = record.get("exit")
    if exit_code is not None and (type(exit_code) is not int or exit_code != 0):
        reasons.append(f"exit={exit_code}")
    if record.get("timed_out") is True:
        reasons.append("timed_out=true")
    verdict, _ = _rubric_fields(record)
    if verdict is not None and verdict != "pass":
        reasons.append(f"rubric.verdict={verdict}")
    return reasons


def is_failure(record):
    return bool(failure_reasons(record))


def _relative_path(path, base):
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def build_entry(path, record, base, reasons):
    verdict, reason = _rubric_fields(record)
    return {
        "skill": record.get("skill"),
        "case": record.get("case"),
        "model": record.get("model"),
        "run_id": record.get("run_id"),
        "exit": record.get("exit"),
        "timed_out": record.get("timed_out"),
        "gate": record.get("gate"),
        "judge_verdict": verdict,
        "judge_reason": reason,
        "reasons": list(reasons),
        "path": _relative_path(path, base),
    }


def scan(results_dir=RESULTS):
    """Read all result JSON files; return failures, file count and invalid files."""
    base = Path(results_dir)
    if base.exists() and not base.is_dir():
        raise ValueError(f"results path is not a directory: {base}")
    if not base.is_dir():
        return {"files": 0, "failures": [], "invalid": []}
    files = sorted(path for path in base.rglob("*.json") if path.is_file())
    failures, invalid = [], []
    for path in files:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            invalid.append({"path": _relative_path(path, base),
                            "error": f"{type(exc).__name__}: {exc}"})
            continue
        if not isinstance(record, dict):
            invalid.append({"path": _relative_path(path, base),
                            "error": "not a JSON object"})
            continue
        reasons = failure_reasons(record)
        if reasons:
            failures.append(build_entry(path, record, base, reasons))
    return {"files": len(files), "failures": failures, "invalid": invalid}


def build_report(results_dir=RESULTS, limit=DEFAULT_LIMIT):
    if type(limit) is not int or limit < 1:
        raise ValueError("limit must be an integer >= 1")
    result = scan(results_dir)
    failures = result["failures"]
    return {
        "results_dir": str(Path(results_dir)),
        "files": result["files"],
        "total": len(failures),
        "limit": limit,
        "shown": failures[:limit],
        "invalid": result["invalid"],
    }


def _cell(value):
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value).replace("\r", " ").replace("\n", " ").replace("|", "\\|")


def render_markdown(report):
    lines = [
        "# Error analysis: сбои eval-прогонов",
        "",
        f"каталог: `{Path(report['results_dir']).as_posix()}`",
        f"файлов: {report['files']} · сбоев: {report['total']} · "
        f"показано: {len(report['shown'])} (лимит {report['limit']})",
    ]
    if report["invalid"]:
        lines.append(f"пропущено некорректных файлов: {len(report['invalid'])}")
    if report["files"] == 0:
        lines += ["", "Файлов результатов не найдено — сбоев нет."]
        return "\n".join(lines)
    if report["total"] == 0:
        lines += ["", "Сбоев не найдено."]
        return "\n".join(lines)
    lines += [
        "",
        "| skill | case | model | run_id | exit | timed_out | gate | "
        "judge_verdict | judge_reason | failure | path |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for entry in report["shown"]:
        cells = [
            _cell(entry.get("skill")),
            _cell(entry.get("case")),
            _cell(entry.get("model")),
            _cell(entry.get("run_id")),
            _cell(entry.get("exit")),
            _cell(entry.get("timed_out")),
            _cell(entry.get("gate")),
            _cell(entry.get("judge_verdict")),
            _cell(entry.get("judge_reason")),
            _cell(", ".join(entry.get("reasons") or [])),
            _cell(entry.get("path")),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    if report["total"] > len(report["shown"]):
        lines += [
            "",
            f"Показаны первые {len(report['shown'])} из {report['total']} сбоев; "
            "увеличь --limit, чтобы увидеть остальные.",
        ]
    return "\n".join(lines)


def render_jsonl(report):
    return "".join(json.dumps(entry, ensure_ascii=False) + "\n"
                   for entry in report["shown"])


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--results-dir", default=str(RESULTS))
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    parser.add_argument("--jsonl", action="store_true")
    args = parser.parse_args(argv)
    try:
        report = build_report(args.results_dir, args.limit)
    except (OSError, ValueError) as exc:
        print(f"eval-errors failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if args.jsonl:
        sys.stdout.write(render_jsonl(report))
    else:
        print(render_markdown(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
