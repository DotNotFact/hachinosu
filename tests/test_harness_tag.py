import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import harness_tag

TOOL = Path(__file__).resolve().parents[1] / "tools" / "harness_tag.py"


class HarnessTagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "tester@localhost")
        (self.root / "VERSION").write_text("1.2.3\n", encoding="utf-8")
        (self.root / "README.md").write_text("# test\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "init")

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            capture_output=True, text=True, encoding="utf-8",
            env=harness_tag.git_env(),
        )

    def run_tool(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = harness_tag.main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def head(self):
        return self.git("rev-parse", "HEAD").stdout.strip()

    def tag_commit(self, tag="harness-v1.2.3"):
        proc = self.git("rev-list", "-n", "1", f"refs/tags/{tag}")
        return proc.stdout.strip() if proc.returncode == 0 else None

    def commit_more(self, name="change.txt", text="x\n"):
        (self.root / name).write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", name)

    def test_creates_annotated_tag_on_head(self):
        head = self.head()
        code, out, _ = self.run_tool()
        self.assertEqual(code, 0)
        self.assertIn("harness-v1.2.3", out)
        self.assertEqual(self.tag_commit(), head)
        proc = self.git("cat-file", "-t", "refs/tags/harness-v1.2.3")
        self.assertEqual(proc.stdout.strip(), "tag")  # annotated

    def test_idempotent_when_tag_already_on_head(self):
        self.assertEqual(self.run_tool()[0], 0)
        code, out, _ = self.run_tool()
        self.assertEqual(code, 0)
        self.assertIn("уже на HEAD", out)

    def test_conflict_refuses_to_move_tag(self):
        first = self.head()
        self.assertEqual(self.run_tool()[0], 0)
        self.commit_more()
        code, _, err = self.run_tool()
        self.assertEqual(code, 1)
        self.assertIn("конфликт", err)
        self.assertEqual(self.tag_commit(), first)  # тег не перенесён

    def test_check_mode_never_creates(self):
        code, _, err = self.run_tool("--check")
        self.assertEqual(code, 1)
        self.assertIn("missing", err)
        self.assertIsNone(self.tag_commit())
        self.assertEqual(self.run_tool()[0], 0)
        self.assertEqual(self.run_tool("--check")[0], 0)
        self.commit_more()
        self.assertEqual(self.run_tool("--check")[0], 1)  # conflict, не создан

    def test_custom_message(self):
        code, _, _ = self.run_tool("--message", "своя формулировка")
        self.assertEqual(code, 0)
        proc = self.git("tag", "-n", "1", "harness-v1.2.3")
        self.assertIn("своя формулировка", proc.stdout)

    def test_bad_version_or_missing_file_exit_2(self):
        for text in ("abc\n", "1.2\n", "v1.2.3\n", ""):
            with self.subTest(text=text):
                (self.root / "VERSION").write_text(text, encoding="utf-8")
                self.assertEqual(self.run_tool()[0], 2)
        (self.root / "VERSION").unlink()
        self.assertEqual(self.run_tool()[0], 2)

    def test_not_a_repo_and_empty_repo_exit_2(self):
        plain = Path(self.tmp.name) / "plain"
        plain.mkdir()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = harness_tag.main(["--root", str(plain)])
        self.assertEqual(code, 2)
        empty = Path(self.tmp.name) / "empty"
        empty.mkdir()
        subprocess.run(["git", "-C", str(empty), "init", "-q"], check=True,
                       env=harness_tag.git_env())
        (empty / "VERSION").write_text("0.1.0\n", encoding="utf-8")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = harness_tag.main(["--root", str(empty)])
        self.assertEqual(code, 2)

    def test_cli_subprocess_smoke(self):
        proc = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(TOOL),
             "--root", str(self.root), "--check"],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 1)  # тега ещё нет
        proc = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(TOOL),
             "--root", str(self.root)],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("harness-v1.2.3", proc.stdout)


if __name__ == "__main__":
    unittest.main()
