"""Sandbox backend contract (Docker and explicit WSL, fail-closed).

The Docker backend mounts only the working directory into /workspace,
drops capabilities, disables network by default, and rejects unsafe cwd.
The WSL backend is an explicit Windows-only option that runs argv inside a
named WSL distribution with the validated cwd as working directory.
The `none` backend is allowed only with the explicit unsafe flag.
No real container is started unless run() is called and the backend is
available; an unavailable requested backend fails closed.

CLI:
  python tools\\sandbox.py plan --cwd DIR --image IMAGE [--backend docker|wsl]
      [--distro NAME] -- <argv...>
  python tools\\sandbox.py run  --cwd DIR [--image IMAGE] [--backend docker|wsl|none]
      [--distro NAME] [--timeout N] [--unsafe-no-sandbox] -- <argv...>
"""
import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPARSE_POINT = 0x400
IMAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,200}$")
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,64}$")
FORBIDDEN_CWD_NAMES = {".ssh", ".gnupg", ".aws", ".azure", ".config"}
WSL_EXE = "wsl.exe"
DEFAULT_DISTRO = "Ubuntu"
BACKENDS = ("docker", "wsl", "none")


def _is_reparse(path):
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & REPARSE_POINT)


def validate_cwd(cwd):
    path = Path(cwd)
    if _is_reparse(path):
        raise ValueError("cwd is a symlink/junction")
    resolved = path.resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError("cwd is not a directory")
    home = Path.home().resolve()
    if resolved == home or resolved in home.parents or resolved == Path(resolved.anchor):
        raise ValueError("unsafe cwd for sandbox mount")
    if resolved.name in FORBIDDEN_CWD_NAMES:
        raise ValueError("sensitive cwd cannot be mounted")
    return resolved


def _validate_argv(argv):
    if (not isinstance(argv, (list, tuple)) or not argv
            or not all(isinstance(arg, str) and arg for arg in argv)):
        raise ValueError("argv must be a non-empty list of strings")
    return list(argv)


def docker_argv(argv, cwd, image, network=False, read_only=True, memory="1g",
                cpus="1", pids_limit=256):
    exec_argv = _validate_argv(argv)
    if not isinstance(image, str) or not IMAGE.fullmatch(image):
        raise ValueError("invalid image")
    if not NAME.fullmatch(str(memory)) or not NAME.fullmatch(str(cpus)):
        raise ValueError("invalid resource limit")
    if type(pids_limit) is not int or not 1 <= pids_limit <= 100000:
        raise ValueError("invalid pids limit")
    resolved = validate_cwd(cwd)
    args = ["docker", "run", "--rm"]
    args += ["--network", "bridge" if network else "none"]
    if read_only:
        args += ["--read-only", "--tmpfs", "/tmp"]
    args += ["--cap-drop", "ALL", "--security-opt", "no-new-privileges",
             "--pids-limit", str(pids_limit), "--memory", str(memory), "--cpus", str(cpus),
             "-v", f"{resolved}:/workspace:rw", "-w", "/workspace", image, *exec_argv]
    return args


def wsl_argv(argv, cwd, distro=DEFAULT_DISTRO):
    exec_argv = _validate_argv(argv)
    if not isinstance(distro, str) or not NAME.fullmatch(distro):
        raise ValueError("invalid wsl distro")
    resolved = validate_cwd(cwd)
    return [WSL_EXE, "-d", distro, "--cd", str(resolved), "--", *exec_argv]


def docker_available():
    return shutil.which("docker") is not None


def wsl_available():
    if sys.platform != "win32":
        return False
    return shutil.which(WSL_EXE) is not None or shutil.which("wsl") is not None


def run(argv, cwd, image=None, backend="docker", timeout=120, network=False,
        read_only=True, memory="1g", cpus="1", pids_limit=256,
        unsafe_no_sandbox=False, distro=DEFAULT_DISTRO):
    if backend == "none":
        if not unsafe_no_sandbox:
            raise ValueError("backend=none requires unsafe_no_sandbox=True")
        print("WARNING: running without sandbox (explicit unsafe flag)", file=sys.stderr)
        return subprocess.run(list(argv), cwd=validate_cwd(cwd), shell=False,
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, check=False)
    if backend == "wsl":
        if not wsl_available():
            raise RuntimeError("wsl sandbox unavailable")
        command = wsl_argv(argv, cwd, distro=distro)
    elif backend == "docker":
        if not docker_available():
            raise RuntimeError("docker sandbox unavailable")
        command = docker_argv(argv, cwd, image, network=network, read_only=read_only,
                               memory=memory, cpus=cpus, pids_limit=pids_limit)
    else:
        raise ValueError("unknown sandbox backend")
    return subprocess.run(command, shell=False, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout, check=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "run"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--cwd", default=".")
        cmd.add_argument("--image")
        cmd.add_argument("--backend", choices=BACKENDS, default="docker")
        cmd.add_argument("--distro", default=DEFAULT_DISTRO)
        cmd.add_argument("--timeout", type=float, default=120.0)
        cmd.add_argument("--network", action="store_true")
        cmd.add_argument("--memory", default="1g")
        cmd.add_argument("--cpus", default="1")
        cmd.add_argument("--pids-limit", type=int, default=256)
        cmd.add_argument("--unsafe-no-sandbox", action="store_true")
        cmd.add_argument("argv", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    exec_argv = list(args.argv)
    if exec_argv and exec_argv[0] == "--":
        exec_argv = exec_argv[1:]
    try:
        if args.command == "plan":
            if args.backend == "wsl":
                result = wsl_argv(exec_argv, args.cwd, distro=args.distro)
            elif args.backend == "docker":
                result = docker_argv(exec_argv, args.cwd, args.image, network=args.network,
                                      memory=args.memory, cpus=args.cpus,
                                      pids_limit=args.pids_limit)
            else:
                raise ValueError("plan is not available for backend=none")
            print(json.dumps(result, ensure_ascii=False))
            return 0
        proc = run(exec_argv, args.cwd, args.image, backend=args.backend,
                    timeout=args.timeout, network=args.network, memory=args.memory,
                    cpus=args.cpus, pids_limit=args.pids_limit,
                    unsafe_no_sandbox=args.unsafe_no_sandbox, distro=args.distro)
    except (OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"sandbox failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if proc.stdout:
        sys.stdout.write(proc.stdout)
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    return proc.returncode if isinstance(proc.returncode, int) else 2


if __name__ == "__main__":
    sys.exit(main())
