#!/usr/bin/env python3
"""Run Hachinosu check tiers from tiers.toml (stdlib only).

Reads tiers.toml with tomllib, validates the schema, resolves {base} (default
HEAD) and {affected} (via tools/affected.py), runs each argv list with
shell=False and a per-command timeout equal to the tier budget, kills the whole
process tree on timeout, and records SLO violations as failures.

CLI:
  python tools/tier_runner.py --tier 0|1|2 [--base SHA] [--root DIR]
      [--config PATH] [--affected] [--json]
Exit: 0 pass, 1 fail/SLO violation, 2 input/config error, 3 blocked,
      4 policy violation.
"""
import argparse
import json
import math
import os
import signal
import subprocess
import sys
import time
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
import affected

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_INPUT = 2
EXIT_BLOCKED = 3
EXIT_POLICY = 4

SHELL_WRAPPERS = {
    "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe",
    "bash", "bash.exe", "sh", "sh.exe",
}
SHELL_FLAGS = {"-c", "/c", "-command", "/command", "-encodedcommand", "-enc"}
OUTPUT_LIMIT = 4000


class InputError(ValueError):
    """Invalid CLI input, TOML syntax or tiers.toml schema."""


class PolicyError(ValueError):
    """Configuration or command violates the local-only policy."""


def _check_policy(argv, where):
    if not argv:
        raise InputError(f"{where}: empty argv")
    name = Path(argv[0]).name.lower()
    if name in SHELL_WRAPPERS and any(arg.lower() in SHELL_FLAGS for arg in argv[1:]):
        raise PolicyError(f"{where}: shell wrapper with inline command is not allowed: {argv[0]}")


def _require_budget(value, field):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InputError(f"{field} must be a number")
    if not math.isfinite(value) or value <= 0:
        raise InputError(f"{field} must be > 0")
    return float(value)


def validate_config(data):
    if not isinstance(data, dict):
        raise InputError("tiers.toml must contain a table")
    schema = data.get("schema")
    if isinstance(schema, bool) or not isinstance(schema, int) or schema != 1:
        raise InputError("schema must be the integer 1")
    for flag in ("paid", "allow_paid", "hosted_ci"):
        if data.get(flag) is True:
            raise PolicyError(f"{flag} = true is not allowed")
    raw_tiers = data.get("tier")
    if not isinstance(raw_tiers, dict) or not raw_tiers:
        raise InputError("missing [tier.*] tables")
    tiers = {}
    for key, raw in raw_tiers.items():
        if not isinstance(key, str) or not key.isdigit():
            raise InputError(f"tier key must be a non-negative integer, got {key!r}")
        number = int(key)
        if number in tiers:
            raise InputError(f"duplicate tier {number}")
        if not isinstance(raw, dict):
            raise InputError(f"tier.{key} must be a table")
        if "budget_s" not in raw:
            raise InputError(f"tier.{key}.budget_s is required")
        budget = _require_budget(raw["budget_s"], f"tier.{key}.budget_s")
        on = raw.get("on", [])
        if not isinstance(on, list) or not all(isinstance(item, str) and item for item in on):
            raise InputError(f"tier.{key}.on must be a list of non-empty strings")
        includes = raw.get("includes", [])
        if (not isinstance(includes, list)
                or any(isinstance(item, bool) or not isinstance(item, int) or item < 0
                       for item in includes)):
            raise InputError(f"tier.{key}.includes must be a list of non-negative integers")
        raw_checks = raw.get("checks")
        if not isinstance(raw_checks, list):
            raise InputError(f"tier.{key}.checks must be a list")
        checks = []
        seen_ids = set()
        for position, item in enumerate(raw_checks, 1):
            if not isinstance(item, dict):
                raise InputError(f"tier.{key}.checks[{position}] must be a table")
            check_id = item.get("id")
            if not isinstance(check_id, str) or not check_id:
                raise InputError(f"tier.{key}.checks[{position}].id must be a non-empty string")
            if check_id in seen_ids:
                raise InputError(f"tier.{key}.checks has duplicate id {check_id!r}")
            seen_ids.add(check_id)
            cmd = item.get("cmd")
            if (not isinstance(cmd, list) or not cmd
                    or not all(isinstance(arg, str) and arg for arg in cmd)):
                raise InputError(
                    f"tier.{key}.checks[{position}].cmd must be a non-empty list of non-empty strings")
            _check_policy(cmd, f"tier.{key}.check {check_id}")
            checks.append({"id": check_id, "cmd": list(cmd)})
        tiers[number] = {
            "budget_s": budget,
            "on": list(on),
            "includes": list(includes),
            "checks": checks,
        }
    for number, tier in tiers.items():
        for include in tier["includes"]:
            if include not in tiers:
                raise InputError(f"tier.{number} includes unknown tier {include}")
    for number in tiers:
        resolve_order(tiers, number)
    return {"schema": 1, "tiers": tiers}


def load_config(path):
    config_path = Path(path)
    try:
        raw = config_path.read_bytes()
    except OSError as exc:
        raise InputError(f"cannot read config {config_path}: {exc}") from exc
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise InputError(f"invalid TOML in {config_path}: {exc}") from exc
    return validate_config(data)


def resolve_order(tiers, target):
    order = []
    state = {}

    def visit(number, trail):
        if state.get(number) == 1:
            cycle = " -> ".join(str(item) for item in trail + [number])
            raise InputError(f"include cycle: {cycle}")
        if state.get(number) == 2:
            return
        state[number] = 1
        for include in tiers[number]["includes"]:
            if include not in tiers:
                raise InputError(f"tier.{number} includes unknown tier {include}")
            visit(include, trail + [number])
        state[number] = 2
        order.append(number)

    visit(target, [])
    return order


def _clip(text, limit=OUTPUT_LIMIT):
    value = text or ""
    if len(value) <= limit:
        return value
    return value[:limit] + "\n[truncated]"


def _check_result(status, exit_code, elapsed_ms, timed_out, slo_violation, detail, stdout, stderr):
    return {
        "status": status,
        "exit_code": exit_code,
        "elapsed_ms": elapsed_ms,
        "timed_out": timed_out,
        "slo_violation": slo_violation,
        "detail": detail,
        "stdout": stdout,
        "stderr": stderr,
    }


def kill_single(proc):
    try:
        proc.kill()
    except OSError:
        return


def kill_process_tree(proc):
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],  # approval-scan: allow kill-process - terminate timed-out tree
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=15, shell=False, check=False)
        except (OSError, subprocess.SubprocessError):
            kill_single(proc)
        if proc.poll() is None:
            kill_single(proc)
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (OSError, ProcessLookupError):
            kill_single(proc)


def run_command(cmd, cwd, timeout_s):
    started = time.monotonic()
    kwargs = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "shell": False,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(cmd, **kwargs)
    except FileNotFoundError as exc:
        elapsed_ms = int(round((time.monotonic() - started) * 1000))
        return _check_result("blocked", 127, elapsed_ms, False, False,
                              f"command not found: {cmd[0]}", "", str(exc))
    except OSError as exc:
        elapsed_ms = int(round((time.monotonic() - started) * 1000))
        return _check_result("fail", 126, elapsed_ms, False, False,
                              f"failed to start: {exc}", "", str(exc))
    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
        returncode = proc.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_process_tree(proc)
        try:
            stdout, stderr = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            kill_single(proc)
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()
            stdout, stderr = "", ""
        returncode = proc.returncode
    elapsed_ms = int(round((time.monotonic() - started) * 1000))
    budget_ms = int(round(timeout_s * 1000))
    slo_violation = timed_out or elapsed_ms > budget_ms
    if returncode is None or (timed_out and returncode == 0):
        returncode = 124
    if timed_out:
        status = "fail"
        detail = f"timeout after {timeout_s:g}s; process tree killed"
    elif returncode != 0:
        status = "fail"
        detail = f"exit code {returncode}"
    elif slo_violation:
        status = "fail"
        detail = f"elapsed {elapsed_ms}ms > budget {budget_ms}ms"
    else:
        status = "ok"
        detail = "ok"
    return _check_result(status, returncode, elapsed_ms, timed_out, slo_violation,
                          detail, _clip(stdout), _clip(stderr))


def expand_cmd(cmd, base, test_modules):
    expanded = []
    for arg in cmd:
        value = arg.replace("{base}", base)
        if "{affected}" in value:
            if not test_modules:
                return None
            if value == "{affected}":
                expanded.extend(test_modules)
            else:
                expanded.append(value.replace("{affected}", " ".join(test_modules)))
        else:
            expanded.append(value)
    return expanded


def _uses_affected(cmd):
    for arg in cmd:
        if "{affected}" in arg or "tools/affected.py" in arg.replace("\\", "/"):
            return True
    return False


def run_tiers(root, config, order, target, base, use_affected):
    tiers = config["tiers"]
    need_affected = use_affected or any(
        _uses_affected(check["cmd"])
        for number in order
        for check in tiers[number]["checks"]
    )
    affected_report = None
    if need_affected:
        affected_report = affected.analyze_repo(root, base=base)
    test_modules = affected_report["test_modules"] if affected_report else []
    checks_report = []
    tier_results = []
    slo_violation = False
    for number in order:
        tier = tiers[number]
        budget = float(tier["budget_s"])
        tier_started = time.monotonic()
        for check in tier["checks"]:
            expanded = expand_cmd(check["cmd"], base, test_modules)
            if expanded is None:
                checks_report.append({
                    "id": check["id"],
                    "tier": number,
                    "cmd": list(check["cmd"]),
                    "status": "skip",
                    "exit_code": 0,
                    "elapsed_ms": 0,
                    "timed_out": False,
                    "slo_violation": False,
                    "detail": "no affected tests",
                    "stdout": "",
                    "stderr": "",
                })
                continue
            _check_policy(expanded, f"tier.{number}.check {check['id']}")
            result = run_command(expanded, root, budget)
            result.update({"id": check["id"], "tier": number, "cmd": expanded})
            checks_report.append(result)
            if result["slo_violation"]:
                slo_violation = True
        tier_elapsed_ms = int(round((time.monotonic() - tier_started) * 1000))
        tier_slo = tier_elapsed_ms > budget * 1000
        if tier_slo:
            slo_violation = True
        tier_results.append({
            "tier": number,
            "budget_s": budget,
            "elapsed_ms": tier_elapsed_ms,
            "slo_violation": tier_slo,
            "checks": [check["id"] for check in tier["checks"]],
        })
    statuses = [check["status"] for check in checks_report]
    if "blocked" in statuses:
        exit_code = EXIT_BLOCKED
    elif any(check["status"] == "fail" for check in checks_report) or slo_violation:
        exit_code = EXIT_FAIL
    else:
        exit_code = EXIT_OK
    report = {
        "schema": 1,
        "tier": target,
        "base": base,
        "mode": affected_report["mode"] if affected_report else "full",
        "reason": affected_report["reason"] if affected_report else None,
        "changed_files": affected_report["changed_files"] if affected_report else [],
        "selected_tests": affected_report["tests"] if affected_report else [],
        "tiers": order,
        "checks": checks_report,
        "tier_results": tier_results,
        "slo_violation": bool(slo_violation),
        "ok": exit_code == EXIT_OK,
        "exit_code": exit_code,
        "summary": {
            "ok": statuses.count("ok"),
            "failed": statuses.count("fail"),
            "skipped": statuses.count("skip"),
            "blocked": statuses.count("blocked"),
            "timed_out": sum(1 for check in checks_report if check["timed_out"]),
        },
    }
    return report


def render_text(report):
    verdict = "PASS" if report["ok"] else "FAIL"
    lines = [
        f"tier {report['tier']}: {verdict} (mode={report['mode']}, "
        f"exit={report['exit_code']}, slo_violation={str(report['slo_violation']).lower()})"
    ]
    if report.get("reason"):
        lines.append(f"  reason: {report['reason']}")
    for check in report["checks"]:
        detail = ""
        if check["status"] != "ok" and check.get("detail"):
            detail = f" - {check['detail']}"
        lines.append(
            f"  [{check['status']}] tier={check['tier']} {check['id']}: "
            f"exit={check['exit_code']} {check['elapsed_ms']}ms{detail}")
        if check["status"] != "ok":
            for stream in ("stdout", "stderr"):
                text = (check.get(stream) or "").rstrip()
                if text:
                    lines.append(f"    {stream}:")
                    for line in text.splitlines()[-30:]:
                        lines.append(f"      {line}")
    summary = report["summary"]
    lines.append(
        f"summary: ok={summary['ok']} failed={summary['failed']} "
        f"skipped={summary['skipped']} blocked={summary['blocked']} "
        f"timed_out={summary['timed_out']}")
    return "\n".join(lines)


def emit_error(as_json, code, message):
    print(f"tier_runner: {message}", file=sys.stderr)
    if as_json:
        print(json.dumps({"schema": 1, "ok": False, "exit_code": code, "error": message},
                         ensure_ascii=False))
    return code


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--tier", type=int, help="tier number to run (0, 1, 2)")
    parser.add_argument("--base", default="HEAD",
                        help="git revision for {base} (default: HEAD)")
    parser.add_argument("--root", default=str(ROOT),
                        help="repository root (default: parent of tools/)")
    parser.add_argument("--config",
                        help="path to tiers.toml (default: <root>/tiers.toml)")
    parser.add_argument("--affected", action="store_true",
                        help="select tests via tools/affected.py and expand {affected}")
    parser.add_argument("--json", action="store_true", dest="as_json",
                        help="print a JSON report to stdout")
    args = parser.parse_args(argv)
    if args.tier is None:
        return emit_error(args.as_json, EXIT_INPUT, "--tier is required (0, 1, 2)")
    if args.tier < 0:
        return emit_error(args.as_json, EXIT_INPUT, "--tier must be a non-negative integer")
    if not args.base.strip():
        return emit_error(args.as_json, EXIT_INPUT, "--base must not be empty")
    root = Path(args.root).resolve()
    if not root.is_dir():
        return emit_error(args.as_json, EXIT_INPUT, f"root is not a directory: {root}")
    config_path = Path(args.config) if args.config else root / "tiers.toml"
    if not config_path.is_absolute() and not config_path.exists():
        alternative = root / config_path
        if alternative.exists():
            config_path = alternative
    try:
        config = load_config(config_path)
        if args.tier not in config["tiers"]:
            raise InputError(f"tier {args.tier} is not defined in {config_path}")
        order = resolve_order(config["tiers"], args.tier)
        report = run_tiers(root, config, order, args.tier, args.base, args.affected)
    except PolicyError as exc:
        return emit_error(args.as_json, EXIT_POLICY, f"policy: {exc}")
    except InputError as exc:
        return emit_error(args.as_json, EXIT_INPUT, str(exc))
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        print(render_text(report))
    return report["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
