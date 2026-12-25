import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "frontier_brief.py"
GIT = shutil.which("git")
sys.path.insert(0, str(ROOT / "tools"))
import frontier_brief

BACKLOG_BASE = (
    "# Бэклог\n\n"
    "| # | Пункт | Статус | Следующий шаг |\n"
    "|---|---|---|---|\n"
    "| 1 | Старый пункт | done | уже было |\n"
    "| 2 | Новый пункт | todo | нужно сделать что-то полезное |\n"
)
BACKLOG_AFTER = (
    "# Бэклог\n\n"
    "| # | Пункт | Статус | Следующий шаг |\n"
    "|---|---|---|---|\n"
    "| 1 | Старый пункт | done | уже было |\n"
    "| 2 | Новый пункт | done 25.12 | реализовано в tools/sample.py, тест tests/test_sample.py OK |\n"
)


def git_env():
    blocked = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX",
               "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"}
    return {key: value for key, value in os.environ.items() if key.upper() not in blocked}


@unittest.skipUnless(GIT, "git required")
class FrontierBriefTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.git("init", "-q")
        self.git("config", "user.email", "tester@localhost")
        self.git("config", "user.name", "Test")
        self.write("README.md", "# demo\n")
        self.write("wiki/backlog.md", BACKLOG_BASE)
        self.write("tools/sample.py", "VALUE = 1\n")
        self.write("tests/test_sample.py",
                   "import sys\nfrom pathlib import Path\nimport unittest\n"
                   "sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))\n"
                   "import sample\nclass T(unittest.TestCase):\n"
                   "    def test_value(self): self.assertEqual(sample.VALUE, 1)\n")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "base")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.write("tools/sample.py", "VALUE = 2\n")
        self.write("wiki/backlog.md", BACKLOG_AFTER)
        self.git("add", ".")
        self.git("commit", "-q", "-m", "implement item 2")
        self.head = self.git("rev-parse", "HEAD").strip()

    def write(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def git(self, *args):
        proc = subprocess.run([GIT, "-C", str(self.root), *args], capture_output=True,
                               text=True, encoding="utf-8", errors="replace",
                               check=False, env=git_env())
        if proc.returncode != 0:
            raise RuntimeError(proc.stdout + proc.stderr)
        return proc.stdout

    def test_cli_builds_brief_with_evidence_and_test_map(self):
        out_file = self.root / "state" / "audits" / "frontier-review-brief.md"
        proc = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(TOOL), "--root", str(self.root),
             "--base", self.base, "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=False, env=git_env())
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["schema"], 1)
        self.assertEqual(data["base"]["sha"], self.base)
        self.assertEqual(data["head"]["sha"], self.head)
        self.assertEqual(data["totals"]["commits"], 1)
        self.assertEqual(data["closed_backlog"][0]["n"], 2)
        self.assertEqual(data["test_map"]["tools/sample.py"], ["tests/test_sample.py"])
        self.assertTrue(out_file.is_file())
        text = out_file.read_text(encoding="utf-8")
        self.assertIn("# Frontier review brief", text)
        self.assertIn("## Протокол ревью", text)
        self.assertIn("python -B -m unittest discover -s tests -q", text)
        self.assertIn("| 2 | Новый пункт | done 25.12 |", text)
        self.assertIn("tools/sample.py", text)

    def test_changed_files_parses_rename_and_renders_it(self):
        # git numstat с --find-renames печатает "старый => новый" одним
        # полем; парсер не должен считать всю строку путём (№127, P2).
        self.git("mv", "README.md", "README2.md")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "rename readme")
        new_head = self.git("rev-parse", "HEAD").strip()
        files = frontier_brief.changed_files(self.root, self.head, new_head)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["path"], "README2.md")
        self.assertEqual(files[0]["renamed_from"], "README.md")
        data = frontier_brief.collect(self.root, base=self.head)
        self.assertEqual(data["changed_files"][0]["renamed_from"], "README.md")
        text = frontier_brief.render_markdown(data)
        self.assertIn("README.md => README2.md", text)

    def test_default_base_is_parent_of_first_today_commit(self):
        out_file = self.root / "brief.md"
        proc = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(TOOL), "--root", str(self.root),
             "--out", str(out_file)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=False, env=git_env())
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("base " + self.base[:12], proc.stdout)
        self.assertIn("frontier-brief:", proc.stdout)

    def test_same_base_and_head_exits_1_and_missing_root_exits_2(self):
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            code = frontier_brief.main(["--root", str(self.root), "--base", self.head])
        self.assertEqual(code, 1)
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            code = frontier_brief.main(["--root", str(self.root / "missing")])
        self.assertEqual(code, 2)

    def test_bad_base_exits_2(self):
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            code = frontier_brief.main(["--root", str(self.root), "--base", "deadbeef"])
        self.assertEqual(code, 2)

    def test_base_not_ancestor_exits_2_and_does_not_write(self):
        # боковая ветка от base: её коммит не является предком HEAD
        self.git("checkout", "-q", "-b", "side", self.base)
        self.write("tools/sample.py", "VALUE = 3\n")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "side change")
        side = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", self.head)
        out_file = self.root / "state" / "audits" / "frontier-review-brief.md"
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text("good brief\n", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            code = frontier_brief.main(["--root", str(self.root), "--base", side,
                                        "--out", str(out_file)])
        self.assertEqual(code, 2)
        self.assertEqual(out_file.read_text(encoding="utf-8"), "good brief\n")


if __name__ == "__main__":
    unittest.main()
