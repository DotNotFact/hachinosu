"""eval_contours.py - два локальных контура прогона evals: fast и full.

fast: только скиллы, изменённые относительно --base (git diff + untracked),
      --repeat 1; без git, изменений или изменённых скиллов - fallback на все
      скиллы с причиной в отчёте.
full: все скиллы, --repeat 3 --min-passes 3.

По умолчанию dry-run (план tools/eval-run.py, модель не вызывается).
--run требует явный --model. JSON-отчёт пишется в
state/audits/eval-contours-<fast|full>.json (или --output) и печатается в
stdout с --json. Hosted CI не используется.

Wilson/stats в отчёте (поля добавлены, старые поля сохранены):
  - results[*].stats — разобранная из stdout eval-run строка `eval_stats: {...}`
    (cases/accepted/attempts/passes/wilson_interval) либо null, если её нет.
  - results[*].wilson_interval — Wilson interval этого скилла или null.
  - summary.stats — {attempts, passes, skills_reported, wilson_interval}.
  - summary.wilson_interval и top-level wilson_interval/stats — та же сводка.
  - null означает «попыток/данных нет», а не ноль.

Holdout:
  --holdout-file PATH пробрасывается в eval-run.py (обычный прогон исключает
  holdout-id, включая настройку); --holdout-only запускает только holdout.
  Без этих флагов команда eval-run.py не меняется.

Регрессионный gate:
  --regression сравнивает текущий прогон с предыдущим отчётом
  state/audits/eval-contours-<mode>.json (или --baseline PATH) ДО записи нового
  отчёта. Ухудшение доли прошедших скиллов/попыток или появление нового
  failed skill -> exit 1 с причинами. Если baseline не найден или непригоден,
  статус честно `baseline_missing` и exit 1 (не OK-обманка).

CLI:
  python tools\\eval_contours.py fast [--root DIR] [--base REF]
  python tools\\eval_contours.py --mode fast --changed-skills a,b --json
  python tools\\eval_contours.py full --regression
  python tools\\eval_contours.py full --regression --baseline state\\audits\\eval-contours-full.json
  python tools\\eval_contours.py full --holdout-file evals\\golden\\holdout.jsonl
  python tools\\eval_contours.py full --holdout-only
Exit: 0 все скиллы прошли, 1 есть провал/регрессия, 2 ошибка входа.
"""
import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTOURS = {
    "fast": {"repeat": 1, "min_passes": 0},
    "full": {"repeat": 3, "min_passes": 3},
}
DEFAULT_TIMEOUT = 120.0
STDOUT_LIMIT = 4000
STDERR_LIMIT = 2000
SKILL_NAME_RE = re.compile(r"^[\w-]+$")
CASES_RE = re.compile(r"кейсов:\s*(\d+)")
ATTEMPTS_RE = re.compile(r"attempts per case:\s*(\d+)")
EVAL_STATS_RE = re.compile(r"^eval_stats:\s*(\{.*\})\s*$", re.MULTILINE)
_EVAL_RUN_MODULE = None


class GitUnavailable(RuntimeError):
    """Git cannot be used to inspect this root; caller falls back to all skills."""


def _git_env():
    blocked = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX",
               "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"}
    return {key: value for key, value in os.environ.items() if key.upper() not in blocked}


def _subprocess_env():
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    return env


def list_skills(root):
    skills_dir = Path(root) / "skills"
    if not skills_dir.is_dir():
        return []
    return [
        item.name for item in sorted(skills_dir.iterdir())
        if item.is_dir() and ((item / "SKILL.md").is_file() or (item / "evals.md").is_file())
    ]


def git_changed_files(root, base):
    if not shutil.which("git"):
        raise GitUnavailable("git executable not found")
    root = Path(root)
    probe = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--is-inside-work-tree"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        shell=False, check=False, env=_git_env(),
    )
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        raise GitUnavailable("not a git repository")
    changed = []
    for args in (
        ["diff", "--name-only", "--relative", "-z", base, "--"],
        ["ls-files", "--others", "--exclude-standard", "-z"],
    ):
        proc = subprocess.run(
            ["git", "-C", str(root), "-c", "core.quotepath=false", *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            shell=False, check=False, env=_git_env(),
        )
        if proc.returncode != 0:
            lines = (proc.stderr or proc.stdout).strip().splitlines()
            detail = lines[0] if lines else f"exit {proc.returncode}"
            raise ValueError(f"git {args[0]} failed: {detail}")
        for entry in proc.stdout.split("\0"):
            if entry:
                changed.append(entry.replace("\\", "/"))
    return sorted(set(changed))


def select_skills(root, mode, base="HEAD", changed_skills=None):
    all_skills = list_skills(root)
    if mode == "full":
        return {
            "source": "all",
            "fallback": False,
            "reason": None,
            "skills": all_skills,
            "changed_files": [],
            "all_skills_count": len(all_skills),
        }
    if changed_skills is not None:
        names = [str(name).strip() for name in changed_skills]
        if not names or any(not SKILL_NAME_RE.fullmatch(name) for name in names):
            raise ValueError("invalid skill name in --changed-skills")
        unknown = sorted(set(names) - set(all_skills))
        if unknown:
            raise ValueError("unknown skill(s) in --changed-skills: " + ", ".join(unknown))
        return {
            "source": "changed_skills_override",
            "fallback": False,
            "reason": "explicit --changed-skills override",
            "skills": sorted(set(names)),
            "changed_files": [],
            "all_skills_count": len(all_skills),
        }
    try:
        changed_files = git_changed_files(root, base)
    except GitUnavailable as exc:
        return {
            "source": "fallback_all",
            "fallback": True,
            "reason": f"{exc}; fallback to all skills",
            "skills": all_skills,
            "changed_files": [],
            "all_skills_count": len(all_skills),
        }
    known = set(all_skills)
    changed = sorted({
        parts[1] for parts in (path.split("/") for path in changed_files)
        if len(parts) >= 3 and parts[0] == "skills" and parts[1] in known
    })
    if changed:
        return {
            "source": "changed_skills",
            "fallback": False,
            "reason": None,
            "skills": changed,
            "changed_files": changed_files,
            "all_skills_count": len(all_skills),
        }
    reason = f"no changed skills since {base}" if changed_files else f"no changes since {base}"
    return {
        "source": "fallback_all",
        "fallback": True,
        "reason": reason + "; fallback to all skills",
        "skills": all_skills,
        "changed_files": changed_files,
        "all_skills_count": len(all_skills),
    }


def parse_changed_skills(values):
    if values is None:
        return None
    names = []
    for value in values:
        for part in str(value).split(","):
            name = part.strip()
            if not name:
                raise ValueError("--changed-skills must not contain empty names")
            names.append(name)
    return names


def eval_run_module():
    """Load sibling tools/eval-run.py to reuse wilson_result without duplication."""
    global _EVAL_RUN_MODULE
    if _EVAL_RUN_MODULE is None:
        path = Path(__file__).resolve().parent / "eval-run.py"
        if not path.is_file():
            raise FileNotFoundError(f"eval-run.py not found: {path}")
        spec = importlib.util.spec_from_file_location("_eval_contours_eval_run", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _EVAL_RUN_MODULE = module
    return _EVAL_RUN_MODULE


def parse_eval_stats(stdout):
    """Parse the last `eval_stats: {...}` line printed by eval-run.py.

    Returns a normalized dict or None when the line is absent/invalid.
    """
    if not isinstance(stdout, str):
        return None
    matches = EVAL_STATS_RE.findall(stdout)
    if not matches:
        return None
    try:
        data = json.loads(matches[-1])
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    attempts = data.get("attempts")
    passes = data.get("passes")
    if (type(attempts) is not int or type(passes) is not int
            or attempts < 0 or passes < 0 or passes > attempts):
        return None
    wilson = data.get("wilson_interval")
    return {
        "cases": data.get("cases"),
        "accepted": data.get("accepted"),
        "attempts": attempts,
        "passes": passes,
        "wilson_interval": wilson if isinstance(wilson, dict) else None,
    }


def build_command(eval_run, skill, params, run=False, model=None,
                   holdout_file=None, holdout_only=False):
    cmd = [
        sys.executable, "-B", "-X", "utf8", str(eval_run), skill,
        "--repeat", str(params["repeat"]),
    ]
    if params["min_passes"]:
        cmd.extend(["--min-passes", str(params["min_passes"])])
    if holdout_file:
        cmd.extend(["--holdout-file", str(holdout_file)])
    if holdout_only:
        cmd.append("--holdout-only")
    if run:
        cmd.extend(["--run", "--model", model])
    return cmd


def _bounded(text, limit):
    if not text:
        return ""
    if len(text) <= limit:
        return text
    return text[-limit:]


def run_skill(root, eval_run, skill, params, timeout, run=False, model=None,
               holdout_file=None, holdout_only=False):
    cmd = build_command(eval_run, skill, params, run=run, model=model,
                         holdout_file=holdout_file, holdout_only=holdout_only)
    started = time.monotonic()
    try:
        proc = subprocess.run(
            cmd, cwd=str(root), capture_output=True, text=True, encoding="utf-8",
            errors="replace", shell=False, timeout=timeout, check=False,
            env=_subprocess_env(),
        )
        returncode, stdout, stderr = proc.returncode, proc.stdout or "", proc.stderr or ""
        timed_out = False
    except subprocess.TimeoutExpired as exc:
        returncode, timed_out = None, True
        stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")
        stderr = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", "replace")
    elapsed = round(time.monotonic() - started, 3)
    cases_match = CASES_RE.search(stdout)
    attempts_match = ATTEMPTS_RE.search(stdout)
    stats = parse_eval_stats(stdout)
    if stats is not None and stats["wilson_interval"] is None and stats["attempts"] > 0:
        stats["wilson_interval"] = eval_run_module().wilson_result(
            stats["passes"], stats["attempts"])
    passed = returncode == 0 and not timed_out
    if timed_out:
        reason = f"timeout after {timeout}s"
    elif returncode != 0:
        reason = f"exit code {returncode}"
    else:
        reason = None
    return {
        "skill": skill,
        "command": cmd,
        "returncode": returncode,
        "passed": passed,
        "timed_out": timed_out,
        "seconds": elapsed,
        "reason": reason,
        "cases": int(cases_match.group(1)) if cases_match else None,
        "attempts_per_case": int(attempts_match.group(1)) if attempts_match else None,
        "stats": stats,
        "wilson_interval": stats["wilson_interval"] if stats else None,
        "stdout": _bounded(stdout, STDOUT_LIMIT),
        "stderr": _bounded(stderr, STDERR_LIMIT),
    }


def load_report(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def find_baseline(root, mode, report_path):
    """Return the previous eval-contours report for this mode, or None."""
    audits = Path(root) / "state" / "audits"
    preferred = audits / f"eval-contours-{mode}.json"
    if preferred.is_file():
        return preferred
    if not audits.is_dir():
        return None
    candidates = []
    for item in audits.glob("eval-contours-*.json"):
        data = load_report(item)
        if data is None:
            continue
        if "mode" in data and data.get("mode") != mode:
            continue
        timestamp = data.get("timestamp") if isinstance(data.get("timestamp"), str) else ""
        candidates.append(((timestamp, item.stat().st_mtime), item))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0])
    return candidates[-1][1]


def _pass_ratio(summary):
    if not isinstance(summary, dict):
        return None
    total = summary.get("skills_total")
    passed = summary.get("skills_passed")
    if type(total) is not int or type(passed) is not int or total <= 0:
        return None
    if passed < 0 or passed > total:
        return None
    return passed / total


def _attempt_ratio(stats):
    if not isinstance(stats, dict):
        return None
    attempts = stats.get("attempts")
    passes = stats.get("passes")
    if type(attempts) is not int or type(passes) is not int:
        return None
    if attempts <= 0 or passes < 0 or passes > attempts:
        return None
    return passes / attempts


def regression_check(current_summary, baseline_report):
    """Compare the current summary with a previous report's summary.

    Regression when the skills pass ratio or attempts pass ratio decreases, or
    when a skill fails now that did not fail in the baseline.
    """
    if not isinstance(baseline_report, dict) or not isinstance(baseline_report.get("summary"), dict):
        return {
            "status": "baseline_missing",
            "reasons": ["baseline report has no summary"],
            "baseline_pass_ratio": None,
            "current_pass_ratio": _pass_ratio(current_summary),
            "baseline_attempt_pass_ratio": None,
            "current_attempt_pass_ratio": None,
            "baseline_summary": None,
        }
    base_summary = baseline_report["summary"]
    if _pass_ratio(base_summary) is None:
        # Битый summary (валидный JSON-словарь без годных skills_total/
        # skills_passed) — не «ok по молчанию»: старый код сравнений не
        # делал и возвращал тихий ok (№127, P2). Контракт: baseline_missing
        # и exit 1. Валидный summary от этого инструмента всегда имеет
        # skills_total >= 1 (пустая selection отсекается раньше).
        return {
            "status": "baseline_missing",
            "reasons": ["baseline summary has no usable skills_total/skills_passed"],
            "baseline_pass_ratio": None,
            "current_pass_ratio": _pass_ratio(current_summary),
            "baseline_attempt_pass_ratio": None,
            "current_attempt_pass_ratio": None,
            "baseline_summary": None,
        }
    reasons = []
    baseline_ratio = _pass_ratio(base_summary)
    current_ratio = _pass_ratio(current_summary)
    if (baseline_ratio is not None and current_ratio is not None
            and current_ratio < baseline_ratio - 1e-9):
        reasons.append(
            f"skills_pass_ratio decreased: {current_ratio:.4f} < {baseline_ratio:.4f}")
    base_failed = base_summary.get("failed_skills")
    current_failed = current_summary.get("failed_skills")
    base_failed = base_failed if isinstance(base_failed, list) else []
    current_failed = current_failed if isinstance(current_failed, list) else []
    new_failed = sorted(set(current_failed) - set(base_failed))
    if new_failed:
        reasons.append("new failed skill(s): " + ", ".join(new_failed))
    baseline_attempt_ratio = _attempt_ratio(base_summary.get("stats"))
    current_attempt_ratio = _attempt_ratio(current_summary.get("stats"))
    if (baseline_attempt_ratio is not None and current_attempt_ratio is not None
            and current_attempt_ratio < baseline_attempt_ratio - 1e-9):
        reasons.append(
            f"attempts_pass_ratio decreased: {current_attempt_ratio:.4f} < {baseline_attempt_ratio:.4f}")
    return {
        "status": "regressed" if reasons else "ok",
        "reasons": reasons,
        "baseline_pass_ratio": baseline_ratio,
        "current_pass_ratio": current_ratio,
        "baseline_attempt_pass_ratio": baseline_attempt_ratio,
        "current_attempt_pass_ratio": current_attempt_ratio,
        "baseline_summary": base_summary,
    }


def run_contour(root, mode, base="HEAD", changed_skills=None, output=None,
                 timeout=DEFAULT_TIMEOUT, run=False, model=None,
                 holdout_file=None, holdout_only=False, regression=False, baseline=None):
    if mode not in CONTOURS:
        raise ValueError(f"unknown mode: {mode}")
    root = Path(root)
    if not root.exists():
        raise FileNotFoundError(f"root not found: {root}")
    if not root.is_dir():
        raise NotADirectoryError(f"root is not a directory: {root}")
    root = root.resolve()
    if run and not model:
        raise ValueError("--run requires an explicit --model")
    if baseline is not None and not regression:
        raise ValueError("--baseline requires --regression")
    eval_run = root / "tools" / "eval-run.py"
    if not eval_run.is_file():
        raise FileNotFoundError(f"eval-run.py not found: {eval_run}")
    params = CONTOURS[mode]
    selection = select_skills(root, mode, base=base, changed_skills=changed_skills)
    if not selection["skills"]:
        raise ValueError("no skills found under skills/")
    if output is None:
        report_path = root / "state" / "audits" / f"eval-contours-{mode}.json"
    else:
        candidate = Path(output)
        report_path = candidate if candidate.is_absolute() else root / candidate
    baseline_path = None
    baseline_report = None
    if regression:
        if baseline is not None:
            candidate = Path(baseline)
            baseline_path = candidate if candidate.is_absolute() else root / candidate
        else:
            baseline_path = find_baseline(root, mode, report_path)
        if baseline_path is not None:
            baseline_report = load_report(baseline_path)
    results = [
        run_skill(root, eval_run, skill, params, timeout, run=run, model=model,
                   holdout_file=holdout_file, holdout_only=holdout_only)
        for skill in selection["skills"]
    ]
    failed = [row for row in results if not row["passed"]]
    known_cases = [row["cases"] for row in results if row["cases"] is not None]
    exit_code = 0 if not failed else 1
    skill_stats = [row["stats"] for row in results if row.get("stats") is not None]
    attempts_total = sum(row["attempts"] for row in skill_stats)
    passes_total = sum(row["passes"] for row in skill_stats)
    wilson_total = None
    if attempts_total > 0:
        wilson_total = eval_run_module().wilson_result(passes_total, attempts_total)
    stats_summary = {
        "attempts": attempts_total,
        "passes": passes_total,
        "skills_reported": len(skill_stats),
        "wilson_interval": wilson_total,
    }
    summary = {
        "skills_total": len(results),
        "skills_passed": len(results) - len(failed),
        "skills_failed": len(failed),
        "cases_total": sum(known_cases) if known_cases else 0,
        "cases_known": len(known_cases) == len(results),
        "failed_skills": [row["skill"] for row in failed],
        "reasons": [{"skill": row["skill"], "reason": row["reason"]} for row in failed],
        "stats": stats_summary,
        "wilson_interval": wilson_total,
    }
    if not regression:
        regression_report = {
            "enabled": False,
            "status": "disabled",
            "baseline": None,
            "baseline_exists": False,
            "reasons": [],
        }
    elif baseline_report is None or not isinstance(baseline_report.get("summary"), dict):
        regression_report = {
            "enabled": True,
            "status": "baseline_missing",
            "baseline": str(baseline_path) if baseline_path is not None else None,
            "baseline_exists": bool(baseline_path is not None and Path(baseline_path).is_file()),
            "reasons": ["no previous eval-contours report with a summary"],
        }
        exit_code = 1
    else:
        outcome = regression_check(summary, baseline_report)
        regression_report = {
            "enabled": True,
            "status": outcome["status"],
            "baseline": str(baseline_path),
            "baseline_exists": True,
            "reasons": outcome["reasons"],
            "baseline_pass_ratio": outcome["baseline_pass_ratio"],
            "current_pass_ratio": outcome["current_pass_ratio"],
            "baseline_attempt_pass_ratio": outcome["baseline_attempt_pass_ratio"],
            "current_attempt_pass_ratio": outcome["current_attempt_pass_ratio"],
            "baseline_summary": outcome["baseline_summary"],
        }
        if outcome["status"] != "ok":
            exit_code = 1
    report = {
        "schema": 1,
        "mode": mode,
        "base": base,
        "dry_run": not run,
        "model": model if run else None,
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "root": str(root),
        "report_path": str(report_path),
        "selection": selection,
        "params": {
            "repeat": params["repeat"],
            "min_passes": params["min_passes"],
            "effective_min_passes": params["min_passes"] or params["repeat"],
            "timeout_s": timeout,
            "run": run,
            "model": model if run else None,
            "holdout_file": str(holdout_file) if holdout_file else None,
            "holdout_only": bool(holdout_only),
        },
        "summary": summary,
        "stats": stats_summary,
        "wilson_interval": wilson_total,
        "regression": regression_report,
        "exit_code": exit_code,
        "results": results,
    }
    try:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = report_path.with_name(report_path.name + ".tmp")
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(report_path)
    except OSError as exc:
        raise OSError(f"cannot write report {report_path}: {exc}") from exc
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("mode_pos", nargs="?", choices=tuple(CONTOURS))
    parser.add_argument("--mode", dest="mode_opt", choices=tuple(CONTOURS))
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--base", default="HEAD")
    parser.add_argument("--changed-skills", action="append", default=None)
    parser.add_argument("--output", default=None)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--model", default=None)
    parser.add_argument("--holdout-file", default=None)
    parser.add_argument("--holdout-only", action="store_true")
    parser.add_argument("--regression", action="store_true")
    parser.add_argument("--baseline", default=None)
    args = parser.parse_args(argv)

    if args.mode_pos and args.mode_opt and args.mode_pos != args.mode_opt:
        print("eval_contours: --mode conflicts with positional mode", file=sys.stderr)
        return 2
    mode = args.mode_opt or args.mode_pos
    if not mode:
        print("eval_contours: mode required: fast or full", file=sys.stderr)
        return 2
    if not args.base.strip():
        print("eval_contours: --base must not be empty", file=sys.stderr)
        return 2
    if args.timeout <= 0:
        print("eval_contours: --timeout must be positive", file=sys.stderr)
        return 2
    if args.changed_skills is not None and mode != "fast":
        print("eval_contours: --changed-skills is only valid with --mode fast", file=sys.stderr)
        return 2
    if args.run and not args.model:
        print("eval_contours: --run requires an explicit --model", file=sys.stderr)
        return 2
    if args.baseline is not None and not args.regression:
        print("eval_contours: --baseline requires --regression", file=sys.stderr)
        return 2
    try:
        changed = parse_changed_skills(args.changed_skills)
    except ValueError as exc:
        print(f"eval_contours: {exc}", file=sys.stderr)
        return 2
    try:
        report = run_contour(
            args.root, mode, base=args.base, changed_skills=changed,
            output=args.output, timeout=args.timeout, run=args.run, model=args.model,
            holdout_file=args.holdout_file, holdout_only=args.holdout_only,
            regression=args.regression, baseline=args.baseline,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"eval_contours: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        summary = report["summary"]
        selection = report["selection"]
        print(
            f"eval_contours: {report['mode']} "
            f"({'dry-run' if report['dry_run'] else 'run'}) · "
            f"skills {summary['skills_passed']}/{summary['skills_total']} passed · "
            f"cases {summary['cases_total']}"
        )
        reason = f": {selection['reason']}" if selection.get("reason") else ""
        print(f"  selection: {selection['source']}{reason} · {', '.join(selection['skills'])}")
        print(f"  report: {report['report_path']}")
        interval = report.get("wilson_interval")
        if interval:
            print(f"  wilson: {interval['low']:.4f}..{interval['high']:.4f} "
                  f"({interval['successes']}/{interval['trials']})")
        else:
            print("  wilson: null (попыток 0 или eval_stats отсутствует)")
        if report["regression"]["enabled"]:
            reg = report["regression"]
            detail = f": {'; '.join(reg['reasons'])}" if reg.get("reasons") else ""
            print(f"  regression: {reg['status']}{detail}")
        for row in report["results"]:
            status = "ok" if row["passed"] else "FAIL"
            extra = f" · {row['reason']}" if row["reason"] else ""
            cases = row["cases"] if row["cases"] is not None else "?"
            print(f"  {status} {row['skill']} · cases {cases} · exit {row['returncode']} · "
                  f"{row['seconds']}s{extra}")
    return report["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
