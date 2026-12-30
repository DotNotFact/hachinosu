"""Isolate a loop run in a git worktree under an ignored directory.

Creates .worktrees/<task>-<ts> with a new branch only after verifying that the
worktree directory is ignored (.gitignore / git check-ignore). Refuses without
git, refuses when the directory is not ignored, and never removes a worktree
with uncommitted changes. Never falls back to working in the main tree.

CLI:
  python tools\\loop_worktree.py create --repo DIR --task NAME [--branch BRANCH]
      [--base REF] [--worktree-dir .worktrees] [--json]
  python tools\\loop_worktree.py remove --repo DIR --path WORKTREE [--json]
  python tools\\loop_worktree.py list --repo DIR [--json]
Exit: 0 success, 1 refused (dirty worktree), 2 input/git error.
"""
import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_WORKTREE_DIR = ".worktrees"
TASK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
REPARSE_POINT = 0x400
EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_ERROR = 2


class LoopWorktreeError(RuntimeError):
    """Refusal or input error (CLI exit 2)."""


class WorktreeDirtyError(LoopWorktreeError):
    """Refused because a worktree has uncommitted changes (CLI exit 1)."""


def _is_reparse(path):
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & REPARSE_POINT)


def require_git():
    exe = shutil.which("git")
    if not exe:
        raise LoopWorktreeError(
            "git not found in PATH; worktree isolation requires git")
    return exe


def _git_env():
    blocked = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX",
               "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"}
    return {key: value for key, value in os.environ.items() if key.upper() not in blocked}


def _git(repo, *args, check=True):
    exe = require_git()
    proc = subprocess.run(
        [exe, "-C", str(repo), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        shell=False, check=False, env=_git_env(),
    )
    if check and proc.returncode != 0:
        message = (proc.stderr or proc.stdout or "").strip()
        raise LoopWorktreeError(
            f"git {' '.join(args)} failed ({proc.returncode}): {message}")
    return proc


def repo_root(repo):
    path = Path(repo)
    if not path.is_dir():
        raise LoopWorktreeError(f"repository directory does not exist: {repo}")
    proc = _git(path, "rev-parse", "--show-toplevel", check=False)
    if proc.returncode != 0 or not proc.stdout.strip():
        message = (proc.stderr or proc.stdout or "").strip()
        raise LoopWorktreeError(f"not a git repository: {repo}: {message}")
    return Path(proc.stdout.strip()).resolve()


def validate_task(task):
    if not isinstance(task, str) or not TASK_RE.fullmatch(task):
        raise LoopWorktreeError(
            "invalid task name: use [A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
    return task


def normalize_worktree_dir(worktree_dir):
    if not isinstance(worktree_dir, str) or not worktree_dir.strip():
        raise LoopWorktreeError("worktree dir must be a non-empty relative path")
    raw = Path(worktree_dir)
    if raw.is_absolute() or ".." in raw.parts or not raw.parts:
        raise LoopWorktreeError(
            "worktree dir must be a relative path inside the repository")
    if any(part in ("", ".") for part in raw.parts):
        raise LoopWorktreeError("worktree dir must be a relative path inside the repository")
    return raw.as_posix()


def is_ignored(root, relative_dir):
    target = relative_dir.rstrip("/") + "/"
    proc = _git(root, "check-ignore", "-q", target, check=False)
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    message = (proc.stderr or proc.stdout or "").strip()
    raise LoopWorktreeError(
        f"git check-ignore failed ({proc.returncode}): {message}")


def _utc_stamp():
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def create_worktree(repo, task, branch=None, base=None,
                     worktree_dir=DEFAULT_WORKTREE_DIR, stamp=None):
    require_git()
    root = repo_root(repo)
    validate_task(task)
    relative_dir = normalize_worktree_dir(worktree_dir)
    if not is_ignored(root, relative_dir):
        raise LoopWorktreeError(
            f"{relative_dir}/ is not ignored; add it to .gitignore and verify "
            f"with `git check-ignore -q {relative_dir}/` before creating a worktree")
    stamp = stamp or _utc_stamp()
    branch = branch or f"loop/{task}-{stamp}"
    if _git(root, "check-ref-format", "--branch", branch, check=False).returncode != 0:
        raise LoopWorktreeError(f"invalid branch name: {branch}")
    if base is not None:
        if _git(root, "rev-parse", "--verify", f"{base}^{{commit}}",
                check=False).returncode != 0:
            raise LoopWorktreeError(f"invalid base ref: {base}")
    if _git(root, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}",
            check=False).returncode == 0:
        raise LoopWorktreeError(f"branch already exists: {branch}")
    worktree_path = (root / relative_dir / f"{task}-{stamp}").resolve()
    try:
        worktree_path.relative_to(root)
    except ValueError:
        raise LoopWorktreeError("worktree path escapes repository")
    if worktree_path.exists():
        raise LoopWorktreeError(f"worktree path already exists: {worktree_path}")
    probe = worktree_path.parent
    while probe != root and probe != probe.parent:
        if probe.exists() and _is_reparse(probe):
            raise LoopWorktreeError(
                f"worktree directory contains a symlink/junction: {probe}")
        probe = probe.parent
    worktree_path.parent.mkdir(parents=True, exist_ok=True)
    args = ["worktree", "add", str(worktree_path), "-b", branch]
    if base is not None:
        args.append(base)
    proc = _git(root, *args, check=False)
    if proc.returncode != 0:
        message = (proc.stderr or proc.stdout or "").strip()
        raise LoopWorktreeError(
            f"git worktree add failed ({proc.returncode}): {message}")
    return {
        "repo": str(root),
        "worktree": str(worktree_path),
        "branch": branch,
        "base": base,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _same_path(first, second):
    return os.path.normcase(str(Path(first).resolve())) == os.path.normcase(
        str(Path(second).resolve()))


def _main_worktree(root):
    proc = _git(root, "rev-parse", "--git-common-dir", check=False)
    if proc.returncode != 0 or not proc.stdout.strip():
        return root
    common = Path(proc.stdout.strip())
    if not common.is_absolute():
        common = root / common
    return common.resolve().parent


def list_worktrees(repo):
    require_git()
    root = repo_root(repo)
    proc = _git(root, "worktree", "list", "--porcelain")
    entries = []
    current = None
    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            if current is not None:
                entries.append(current)
            current = {
                "worktree": line[len("worktree "):],
                "head": None,
                "branch": None,
                "detached": False,
                "bare": False,
                "locked": False,
                "prunable": False,
            }
        elif current is not None and line.strip():
            key, _, value = line.partition(" ")
            if key == "HEAD":
                current["head"] = value
            elif key == "branch":
                current["branch"] = (
                    value[len("refs/heads/"):]
                    if value.startswith("refs/heads/") else value)
            elif key in ("detached", "bare", "locked", "prunable"):
                current[key] = True
    if current is not None:
        entries.append(current)
    return entries


def remove_worktree(repo, path):
    require_git()
    root = repo_root(repo)
    target = Path(path)
    if not target.is_absolute():
        target = root / target
    entries = list_worktrees(root)
    match = next((entry for entry in entries
                  if _same_path(entry["worktree"], target)), None)
    if match is None:
        raise LoopWorktreeError(
            f"not a registered worktree of {root}: {target}")
    main_tree = _main_worktree(root)
    if _same_path(match["worktree"], root) or _same_path(
            match["worktree"], main_tree):
        raise LoopWorktreeError("refusing to remove the main worktree")
    worktree_path = Path(match["worktree"])
    if not worktree_path.is_dir():
        raise LoopWorktreeError(f"worktree directory is missing: {worktree_path}")
    status = _git(worktree_path, "status", "--porcelain",
                   "--untracked-files=all", check=False)
    if status.returncode != 0:
        message = (status.stderr or status.stdout or "").strip()
        raise LoopWorktreeError(
            f"git status failed in worktree ({status.returncode}): {message}")
    changes = [line for line in status.stdout.splitlines() if line.strip()]
    if changes:
        raise WorktreeDirtyError(
            f"refusing to remove dirty worktree ({len(changes)} changes): "
            f"{worktree_path}")
    proc = _git(root, "worktree", "remove", str(worktree_path), check=False)
    if proc.returncode != 0:
        message = (proc.stderr or proc.stdout or "").strip()
        raise LoopWorktreeError(
            f"git worktree remove failed ({proc.returncode}): {message}")
    return {
        "repo": str(root),
        "removed": str(worktree_path),
        "branch": match.get("branch"),
        "branch_kept": True,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create")
    create.add_argument("--repo", required=True)
    create.add_argument("--task", required=True)
    create.add_argument("--branch")
    create.add_argument("--base")
    create.add_argument("--worktree-dir", default=DEFAULT_WORKTREE_DIR)
    create.add_argument("--json", action="store_true")
    remove = sub.add_parser("remove")
    remove.add_argument("--repo", required=True)
    remove.add_argument("--path", required=True)
    remove.add_argument("--json", action="store_true")
    listing = sub.add_parser("list")
    listing.add_argument("--repo", required=True)
    listing.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "create":
            result = create_worktree(
                args.repo, args.task, branch=args.branch, base=args.base,
                worktree_dir=args.worktree_dir)
            if args.json:
                print(json.dumps(result, ensure_ascii=False))
            else:
                print(f"worktree: {result['worktree']}")
                print(f"branch: {result['branch']}")
            return EXIT_OK
        if args.command == "remove":
            result = remove_worktree(args.repo, args.path)
            if args.json:
                print(json.dumps(result, ensure_ascii=False))
            else:
                print(f"removed: {result['removed']}")
                print(f"branch kept: {result['branch']}")
            return EXIT_OK
        entries = list_worktrees(args.repo)
        if args.json:
            print(json.dumps(entries, ensure_ascii=False))
        else:
            for entry in entries:
                branch = entry.get("branch") or "(detached)"
                print(f"{entry['worktree']}  {branch}")
        return EXIT_OK
    except WorktreeDirtyError as exc:
        print(f"loop-worktree refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except LoopWorktreeError as exc:
        print(f"loop-worktree failed: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except (OSError, ValueError) as exc:
        print(f"loop-worktree failed: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
