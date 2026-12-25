import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "loop_worktree.py"
sys.path.insert(0, str(ROOT / "tools"))
import loop_worktree

GIT = shutil.which("git")


def _git_env():
    blocked = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX",
               "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"}
    return {k: v for k, v in os.environ.items() if k.upper() not in blocked}


@unittest.skipUnless(GIT, "git required")
class LoopWorktreeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()

    def git(self, *args, cwd=None):
        proc = subprocess.run(
            [GIT, *args], cwd=cwd or self.repo, capture_output=True,
            text=True, encoding="utf-8", errors="replace", shell=False, env=_git_env())
        if proc.returncode != 0:
            self.fail(f"git {' '.join(args)} failed: {proc.stdout}\n{proc.stderr}")
        return proc.stdout

    def make_repo(self, ignore=True):
        self.git("init", "-q")
        self.git("config", "user.email", "test@localhost")
        self.git("config", "user.name", "Test")
        if ignore:
            (self.repo / ".gitignore").write_text(".worktrees/\n",
                                                  encoding="utf-8")
        (self.repo / "file.txt").write_text("base\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "base")
        return self.git("rev-parse", "HEAD").strip()

    def run_cli(self, *args, env=None):
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(TOOL), *args],
            capture_output=True, text=True, encoding="utf-8", check=False,
            env=env)

    def test_create_makes_isolated_worktree_and_keeps_main_clean(self):
        head = self.make_repo()
        result = loop_worktree.create_worktree(
            self.repo, "job-a", stamp="20260101T000000000000Z")
        wt = Path(result["worktree"])
        self.assertTrue(wt.is_dir())
        self.assertEqual(wt.parent, (self.repo / ".worktrees").resolve())
        self.assertEqual(wt.name, "job-a-20260101T000000000000Z")
        self.assertEqual(result["branch"],
                         "loop/job-a-20260101T000000000000Z")
        self.assertEqual((wt / "file.txt").read_text(encoding="utf-8"),
                         "base\n")
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), head)
        self.assertEqual(self.git("status", "--porcelain").strip(), "")
        self.assertEqual(
            self.git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt).strip(),
            result["branch"])
        entries = loop_worktree.list_worktrees(self.repo)
        self.assertEqual(len(entries), 2)
        self.assertTrue(any(loop_worktree._same_path(entry["worktree"], wt)
                            for entry in entries))

    def test_create_explicit_branch_and_base(self):
        head = self.make_repo()
        (self.repo / "file.txt").write_text("second\n", encoding="utf-8")
        self.git("commit", "-q", "-am", "second")
        result = loop_worktree.create_worktree(
            self.repo, "task-b", branch="loop/custom", base=head,
            stamp="20260101T000001000000Z")
        wt = Path(result["worktree"])
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=wt).strip(), head)
        self.assertEqual((wt / "file.txt").read_text(encoding="utf-8"),
                         "base\n")

    def test_refuses_when_worktree_dir_is_not_ignored(self):
        self.make_repo(ignore=False)
        with self.assertRaises(loop_worktree.LoopWorktreeError) as ctx:
            loop_worktree.create_worktree(self.repo, "job-a")
        self.assertIn("git check-ignore", str(ctx.exception))
        self.assertIn(".gitignore", str(ctx.exception))
        self.assertFalse((self.repo / ".worktrees").exists())

    def test_refuses_without_git(self):
        self.make_repo()
        with mock.patch.object(loop_worktree.shutil, "which",
                                return_value=None):
            with self.assertRaises(loop_worktree.LoopWorktreeError) as ctx:
                loop_worktree.create_worktree(self.repo, "job-a")
            self.assertIn("git not found", str(ctx.exception))
            with self.assertRaises(loop_worktree.LoopWorktreeError) as ctx:
                loop_worktree.remove_worktree(self.repo, self.repo)
            self.assertIn("git not found", str(ctx.exception))

    def test_cli_refuses_without_git(self):
        self.make_repo()
        proc = self.run_cli(
            "create", "--repo", str(self.repo), "--task", "job-a",
            env={**os.environ, "PATH": ""})
        self.assertEqual(proc.returncode, 2)
        self.assertIn("git not found", proc.stderr)

    def test_remove_refuses_dirty_worktree(self):
        self.make_repo()
        result = loop_worktree.create_worktree(
            self.repo, "task-d", stamp="20260101T000002000000Z")
        wt = Path(result["worktree"])
        (wt / "untracked.txt").write_text("dirty\n", encoding="utf-8")
        with self.assertRaises(loop_worktree.WorktreeDirtyError):
            loop_worktree.remove_worktree(self.repo, wt)
        self.assertTrue((wt / "untracked.txt").is_file())
        self.assertTrue(any(
            loop_worktree._same_path(entry["worktree"], wt)
            for entry in loop_worktree.list_worktrees(self.repo)))
        (wt / "untracked.txt").unlink()
        (wt / "file.txt").write_text("changed\n", encoding="utf-8")
        with self.assertRaises(loop_worktree.WorktreeDirtyError):
            loop_worktree.remove_worktree(self.repo, wt)
        self.assertTrue(wt.is_dir())
        self.git("checkout", "--", "file.txt", cwd=wt)
        removed = loop_worktree.remove_worktree(self.repo, wt)
        self.assertEqual(removed["branch"], result["branch"])
        self.assertEqual(len(loop_worktree.list_worktrees(self.repo)), 1)
        self.assertFalse(wt.exists())
        self.assertEqual(self.git("status", "--porcelain").strip(), "")
        branch = subprocess.run(
            [GIT, "show-ref", "--verify", "--quiet",
             f"refs/heads/{result['branch']}"],
            cwd=self.repo, shell=False, env=_git_env())
        self.assertEqual(branch.returncode, 0)

    def test_remove_refuses_main_and_unregistered(self):
        self.make_repo()
        with self.assertRaises(loop_worktree.LoopWorktreeError) as ctx:
            loop_worktree.remove_worktree(self.repo, self.repo)
        self.assertIn("main worktree", str(ctx.exception))
        with self.assertRaises(loop_worktree.LoopWorktreeError) as ctx:
            loop_worktree.remove_worktree(self.repo, self.repo / "nope")
        self.assertIn("not a registered worktree", str(ctx.exception))

    def test_rejects_unsafe_inputs(self):
        self.make_repo()
        for task in ("", "../escape", "a/b", "a b", ".hidden"):
            with self.assertRaises(loop_worktree.LoopWorktreeError):
                loop_worktree.create_worktree(self.repo, task)
        for wdir in ("../outside", str(self.repo / "abs"), ""):
            with self.assertRaises(loop_worktree.LoopWorktreeError):
                loop_worktree.create_worktree(self.repo, "job-a",
                                               worktree_dir=wdir)
        with self.assertRaises(loop_worktree.LoopWorktreeError):
            loop_worktree.create_worktree(self.repo, "job-a",
                                           branch="bad branch")
        self.assertFalse((self.repo / ".worktrees").exists())

    def test_cli_create_list_remove_roundtrip(self):
        self.make_repo()
        created = self.run_cli("create", "--repo", str(self.repo),
                                "--task", "cli", "--json")
        self.assertEqual(created.returncode, 0, created.stderr)
        result = json.loads(created.stdout)
        wt = Path(result["worktree"])
        self.assertTrue(wt.is_dir())
        listed = self.run_cli("list", "--repo", str(self.repo), "--json")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        entries = json.loads(listed.stdout)
        self.assertEqual(len(entries), 2)
        (wt / "dirty.txt").write_text("x\n", encoding="utf-8")
        refused = self.run_cli("remove", "--repo", str(self.repo),
                                "--path", str(wt))
        self.assertEqual(refused.returncode, 1)
        self.assertIn("dirty", refused.stderr.lower())
        (wt / "dirty.txt").unlink()
        removed = self.run_cli("remove", "--repo", str(self.repo),
                                "--path", str(wt), "--json")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(json.loads(removed.stdout)["removed"],
                         str(wt.resolve()))
        self.assertFalse(wt.exists())


if __name__ == "__main__":
    unittest.main()
