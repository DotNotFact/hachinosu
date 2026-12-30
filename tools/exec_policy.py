"""Executable argv policy and append-only command audit.

validate() accepts only a non-empty argv list of strings, rejects shell
wrappers unless explicitly allowed, requires -- before positional paths,
rejects unknown options outside the allowlist, and confines cwd to allowed
roots without symlink/junction tricks (including parents).
run() executes with shell=False, consults the approval gate for shell wrappers
and for policies with decision "ask", and writes only bounded metadata to the
append-only audit log state/audit/commands-YYYY-MM-DD.jsonl by default.

CLI:
  python tools\\exec_policy.py run [--cwd DIR] [--root DIR] [--timeout N]
      [--audit-dir DIR] [--allow-shell] [--allow-option OPT]
      [--approval-id ID] [--approval-dir DIR] -- <argv...>
Exit: 0 success, 1 child/approval failure, 2 policy/input error.
"""
import argparse
import importlib.util
import json
import os
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPARSE_POINT = 0x400
DEFAULT_AUDIT_DIR = "state/audit"
DEFAULT_OPTIONS = frozenset({
    "-c", "-m", "-b", "-x", "-u", "-i", "-q", "-v", "--version", "--help", "--json",
    "-noprofile", "-file",
})
SHELL_WRAPPERS = {
    "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe",
    "bash", "bash.exe", "sh", "sh.exe",
}
SHELL_FLAGS = {"-c", "/c", "-command", "/command", "-encodedcommand", "-enc"}


def _is_reparse(path):
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & REPARSE_POINT)


def _linked(path):
    """True if path or any of its parents is a symlink/junction (reparse point)."""
    for candidate in (path, *path.parents):
        if _is_reparse(candidate):
            return True
    return False


def _resolve_inside(path, roots):
    resolved = Path(path).resolve()
    for root in roots:
        root = Path(root).resolve()
        if resolved == root or root in resolved.parents:
            return resolved
    raise ValueError("path outside allowed roots")


def _is_shell_wrapper(argv):
    name = Path(argv[0]).name.lower()
    return name in SHELL_WRAPPERS and any(arg.lower() in SHELL_FLAGS for arg in argv[1:])


def _option_name(arg):
    return arg.split("=", 1)[0].lower()


def validate(argv, cwd, roots, allow_shell=False, allowed_options=None):
    if (not isinstance(argv, (list, tuple)) or not argv
            or not all(isinstance(arg, str) and arg for arg in argv)):
        raise ValueError("argv must be a non-empty list of strings")
    argv = list(argv)
    if _is_shell_wrapper(argv) and not allow_shell:
        raise ValueError("shell wrapper requires explicit approval")
    options = DEFAULT_OPTIONS if allowed_options is None else {
        str(option).lower() for option in allowed_options}
    cwd_path = Path(cwd)
    if _linked(cwd_path):
        raise ValueError("cwd is a symlink/junction")
    resolved_cwd = _resolve_inside(cwd_path, roots)
    if not resolved_cwd.is_dir():
        raise ValueError("cwd is not a directory")
    seen_separator = False
    for index, arg in enumerate(argv[1:], 1):
        if arg == "--":
            seen_separator = True
            continue
        if seen_separator:
            continue
        path_like = "/" in arg or "\\" in arg
        if arg.startswith("-") and arg != "-":
            name = _option_name(arg)
            if name not in options:
                raise ValueError(f"unknown option: {name}")
            if path_like:
                raise ValueError("option value with a path is not allowed")
            continue
        if path_like:
            if index == 1 and arg.lower().endswith((".py", ".ps1", ".js", ".ts", ".sh")):
                _resolve_inside(resolved_cwd / arg, [resolved_cwd])
                continue
            raise ValueError("positional path requires --")
    return argv


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _audit_path(audit_dir, root):
    base = Path(audit_dir)
    if not base.is_absolute():
        base = Path(root) / base
    base.mkdir(parents=True, exist_ok=True)
    return base / f"commands-{datetime.now(timezone.utc).strftime('%Y-%m-%d')}.jsonl"


def _write_audit(audit_dir, root, record):
    if audit_dir is None:
        return
    path = _audit_path(audit_dir, root)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _decision_record(argv, cwd, exit_code, elapsed_ms, approval_id, decision):
    return {
        "ts": _now(),
        "argv": argv,
        "cwd": str(cwd),
        "exit_code": exit_code,
        "elapsed_ms": elapsed_ms,
        "approval_id": approval_id or None,
        "decision": decision,
    }


def run(argv, cwd, roots, timeout=60, audit_dir=DEFAULT_AUDIT_DIR, allow_shell=False,
        approval_gate=None, approval_id=None, allowed_options=None):
    checked = validate(argv, cwd, roots, allow_shell=allow_shell, allowed_options=allowed_options)
    resolved_cwd = _resolve_inside(cwd, roots)
    audit_root = Path(roots[0]).resolve()
    decision = "policy-allow"
    shell_wrapper = allow_shell or _is_shell_wrapper(checked)
    if shell_wrapper:
        if approval_gate is None or not approval_id:
            record = _decision_record(checked, resolved_cwd, None, 0, approval_id, "shell-denied")
            _write_audit(audit_dir, audit_root, record)
            return {**record, "stdout": "", "stderr": ""}
        code = approval_gate(approval_id) if callable(approval_gate) else approval_gate.check(approval_id)
        if code == 3:
            record = _decision_record(checked, resolved_cwd, None, 0, approval_id, "approval-pending")
            _write_audit(audit_dir, audit_root, record)
            return {**record, "stdout": "", "stderr": ""}
        if code != 0:
            record = _decision_record(checked, resolved_cwd, None, 0, approval_id, "approval-denied")
            _write_audit(audit_dir, audit_root, record)
            return {**record, "stdout": "", "stderr": ""}
        decision = "shell-approved"
    elif approval_gate is not None and hasattr(approval_gate, "resolve"):
        policy = approval_gate.resolve("exec")
        if policy == "deny":
            record = _decision_record(checked, resolved_cwd, None, 0, approval_id, "policy-denied")
            _write_audit(audit_dir, audit_root, record)
            return {**record, "stdout": "", "stderr": ""}
        if policy == "ask":
            if not approval_id:
                record = _decision_record(checked, resolved_cwd, None, 0, approval_id, "unavailable")
                _write_audit(audit_dir, audit_root, record)
                return {**record, "stdout": "", "stderr": ""}
            code = approval_gate(approval_id) if callable(approval_gate) else approval_gate.check(approval_id)
            if code == 3:
                record = _decision_record(checked, resolved_cwd, None, 0, approval_id, "approval-pending")
                _write_audit(audit_dir, audit_root, record)
                return {**record, "stdout": "", "stderr": ""}
            if code != 0:
                record = _decision_record(checked, resolved_cwd, None, 0, approval_id, "approval-denied")
                _write_audit(audit_dir, audit_root, record)
                return {**record, "stdout": "", "stderr": ""}
            decision = "policy-approved"
    started = time.monotonic()
    exit_code = None
    error = None
    try:
        proc = subprocess.run(
            checked, cwd=resolved_cwd, shell=False, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, check=False)
        exit_code = proc.returncode
        stdout, stderr = proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        error = "TimeoutExpired"
        stdout, stderr = "", ""
    except OSError as exc:
        error = type(exc).__name__
        stdout, stderr = "", ""
    elapsed_ms = round((time.monotonic() - started) * 1000)
    record = _decision_record(checked, resolved_cwd, exit_code, elapsed_ms, approval_id,
                               "exec-error" if error else decision)
    if error:
        record["error"] = error
    _write_audit(audit_dir, audit_root, record)
    return {**record, "stdout": stdout, "stderr": stderr}


def _load_gate(directory):
    if not directory:
        return None
    path = Path(__file__).with_name("approval-gate.py")
    spec = importlib.util.spec_from_file_location("approval_gate", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.ApprovalGate(directory)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    command = sub.add_parser("run")
    command.add_argument("--cwd", default=".")
    command.add_argument("--root", action="append", default=[])
    command.add_argument("--timeout", type=float, default=60.0)
    command.add_argument("--audit-dir", default=DEFAULT_AUDIT_DIR)
    command.add_argument("--allow-shell", action="store_true")
    command.add_argument("--allow-option", action="append", default=[])
    command.add_argument("--approval-id")
    command.add_argument("--approval-dir")
    command.add_argument("argv", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    exec_argv = list(args.argv)
    if exec_argv and exec_argv[0] == "--":
        exec_argv = exec_argv[1:]
    roots = args.root or [str(ROOT)]
    options = None if not args.allow_option else args.allow_option
    try:
        gate = _load_gate(args.approval_dir)
        result = run(exec_argv, args.cwd, roots, timeout=args.timeout,
                      audit_dir=args.audit_dir, allow_shell=args.allow_shell,
                      approval_gate=gate, approval_id=args.approval_id,
                      allowed_options=options)
    except (OSError, TypeError, ValueError, RuntimeError) as exc:
        print(f"exec-policy failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if result.get("stdout"):
        sys.stdout.write(result["stdout"])
    if result.get("stderr"):
        sys.stderr.write(result["stderr"])
    print(json.dumps({key: result.get(key) for key in
                       ("exit_code", "decision", "elapsed_ms", "approval_id", "error") if key in result},
                      ensure_ascii=False), file=sys.stderr)
    if result.get("exit_code") == 0:
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
