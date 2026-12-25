"""eval_contours.py - два локальных контура прогона evals: fast и full.

fast: только скиллы, изменённые относительно --base (git diff + untracked),
      --repeat 1; без git, изменений или изменённых скиллов - fallback на все
      скиллы с причиной в отчёте.
full: все скиллы, --repeat 3 --min-passes 3.

По умолчанию dry-run (план tools/eval-run.py, модель не вызывается).
--run требует явный --model. JSON-отчёт пишется в
state/audits/eval-contours-<fast|full>.json (или --output) и печатается в
stdout с --json. Hosted CI не используется.

CLI:
  python tools\\eval_contours.py fast [--root DIR] [--base REF]
  python tools\\eval_contours.py --mode fast --changed-skills a,b --json
  python tools\\eval_contours.py full
Exit: 0 все скиллы прошли, 1 есть провал, 2 ошибка входа.
"""
import argparse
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


def build_command(eval_run, skill, params, run=False, model=None):
    cmd = [
        sys.executable, "-B", "-X", "utf8", str(eval_run), skill,
        "--repeat", str(params["repeat"]),
    ]
    if params["min_passes"]:
        cmd.extend(["--min-passes", str(params["min_passes"])])
    if run:
        cmd.extend(["--run", "--model", model])
    return cmd


def _bounded(text, limit):
    if not text:
        return ""
    if len(text) <= limit:
        return text
    return text[-limit:]


def run_skill(root, eval_run, skill, params, timeout, run=False, model=None):
    cmd = build_command(eval_run, skill, params, run=run, model=model)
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
        "stdout": _bounded(stdout, STDOUT_LIMIT),
        "stderr": _bounded(stderr, STDERR_LIMIT),
    }


def run_contour(root, mode, base="HEAD", changed_skills=None, output=None,
                 timeout=DEFAULT_TIMEOUT, run=False, model=None):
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
    results = [
        run_skill(root, eval_run, skill, params, timeout, run=run, model=model)
        for skill in selection["skills"]
    ]
    failed = [row for row in results if not row["passed"]]
    known_cases = [row["cases"] for row in results if row["cases"] is not None]
    exit_code = 0 if not failed else 1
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
        },
        "summary": {
            "skills_total": len(results),
            "skills_passed": len(results) - len(failed),
            "skills_failed": len(failed),
            "cases_total": sum(known_cases) if known_cases else 0,
            "cases_known": len(known_cases) == len(results),
            "failed_skills": [row["skill"] for row in failed],
            "reasons": [{"skill": row["skill"], "reason": row["reason"]} for row in failed],
        },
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
    try:
        changed = parse_changed_skills(args.changed_skills)
    except ValueError as exc:
        print(f"eval_contours: {exc}", file=sys.stderr)
        return 2
    try:
        report = run_contour(
            args.root, mode, base=args.base, changed_skills=changed,
            output=args.output, timeout=args.timeout, run=args.run, model=args.model,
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
        for row in report["results"]:
            status = "ok" if row["passed"] else "FAIL"
            extra = f" · {row['reason']}" if row["reason"] else ""
            cases = row["cases"] if row["cases"] is not None else "?"
            print(f"  {status} {row['skill']} · cases {cases} · exit {row['returncode']} · "
                  f"{row['seconds']}s{extra}")
    return report["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
