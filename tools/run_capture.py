"""Run an argv command without a shell and capture full output to a file.

The complete stdout/stderr goes to scratch\\outputs\\<slug>-<timestamp>.log.
The console receives only metadata and a bounded preview (first/last N lines).
The child's exit code is returned.

CLI:
  python tools\\run_capture.py [--cwd DIR] [--root DIR] [--timeout N]
      [--preview N] [--max-bytes N] [--output-dir DIR] -- <argv...>
"""
import argparse
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

_TOOLS = str(Path(__file__).resolve().parent)
if _TOOLS not in sys.path:
    sys.path.insert(0, _TOOLS)

import exec_policy

ROOT = Path(__file__).resolve().parents[1]
SLUG = re.compile(r"[^A-Za-z0-9_.-]+")


def _slug(argv):
    raw = Path(argv[0]).name or "command"
    return SLUG.sub("_", raw)[:48] or "command"


def _preview(text, lines):
    all_lines = text.splitlines()
    if len(all_lines) <= lines * 2:
        return "\n".join(all_lines)
    head = "\n".join(all_lines[:lines])
    tail = "\n".join(all_lines[-lines:])
    return f"{head}\n... ({len(all_lines) - lines * 2} lines omitted) ...\n{tail}"


def run_capture(argv, cwd, root=None, timeout=300, preview_lines=20, max_bytes=None,
                 output_dir=None):
    roots = [Path(root or cwd)]
    checked = exec_policy.validate(argv, cwd, roots)
    cwd_path = Path(cwd).resolve()
    base = Path(output_dir) if output_dir else Path(root or ROOT) / "scratch" / "outputs"
    if not base.is_absolute():
        base = cwd_path / base
    base.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = base / f"{_slug(checked)}-{stamp}.log"
    started = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(checked, cwd=cwd_path, shell=False, capture_output=True,
                               text=True, encoding="utf-8", errors="replace",
                               timeout=timeout, check=False)
        exit_code = proc.returncode
        stdout, stderr = proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        timed_out = True
        exit_code = 124
        stdout, stderr = "", "TimeoutExpired"
    except OSError as exc:
        exit_code = 2
        stdout, stderr = "", f"{type(exc).__name__}: {exc}"
    elapsed_ms = round((time.monotonic() - started) * 1000)
    full = (f"# exit_code: {exit_code}\n"
            f"# argv: {json.dumps(checked, ensure_ascii=False)}\n"
            f"# cwd: {cwd_path}\n"
            f"# elapsed_ms: {elapsed_ms}\n"
            f"--- stdout ---\n{stdout}\n--- stderr ---\n{stderr}")
    raw = full.encode("utf-8")
    truncated = False
    if max_bytes is not None and max_bytes > 0 and len(raw) > max_bytes:
        truncated = True
        raw = raw[:max_bytes] + f"\n[truncated: {len(raw) - max_bytes} bytes omitted]\n".encode("utf-8")
    path.write_bytes(raw)
    combined = "\n".join(part for part in (stdout.rstrip("\n"), stderr.rstrip("\n")) if part)
    return {
        "argv": checked,
        "cwd": str(cwd_path),
        "exit_code": exit_code,
        "timed_out": timed_out,
        "elapsed_ms": elapsed_ms,
        "bytes": len(raw),
        "truncated": truncated,
        "path": str(path),
        "preview": _preview(combined, max(1, preview_lines)),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cwd", default=".")
    parser.add_argument("--root")
    parser.add_argument("--timeout", type=float, default=300.0)
    parser.add_argument("--preview", type=int, default=20)
    parser.add_argument("--max-bytes", type=int)
    parser.add_argument("--output-dir")
    parser.add_argument("argv", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    exec_argv = list(args.argv)
    if exec_argv and exec_argv[0] == "--":
        exec_argv = exec_argv[1:]
    try:
        result = run_capture(exec_argv, args.cwd, root=args.root, timeout=args.timeout,
                              preview_lines=args.preview, max_bytes=args.max_bytes,
                              output_dir=args.output_dir)
    except (OSError, TypeError, ValueError) as exc:
        print(f"run-capture failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(f"exit={result['exit_code']} bytes={result['bytes']} path={result['path']}")
    print(result["preview"])
    return result["exit_code"] if 0 <= result["exit_code"] <= 255 else 2


if __name__ == "__main__":
    sys.exit(main())
