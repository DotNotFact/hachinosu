"""Tests for tools/affected.py on temporary git repositories."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import affected

GIT = shutil.which("git")
NESTED_CODE = ("import runpy; runpy.run_path("
                + repr("tools/spec_tool.py") + ")")


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _git_env():
    blocked = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX",
               "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"}
    return {k: v for k, v in os.environ.items() if k.upper() not in blocked}


class AffectedRepositoryFixture(unittest.TestCase):
    def setUp(self):
        if not GIT:
            self.skipTest("git required")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.git("init", "-q")
        self.git("config", "user.email", "tester@localhost")
        self.git("config", "user.name", "Test")
        write(self.root / "README.md", "# demo\n")
        write(self.root / "tools" / "base.py", "VALUE = 1\n")
        write(self.root / "tools" / "chain.py", "import base\nCHAIN = base.VALUE + 1\n")
        write(self.root / "tools" / "spec_tool.py", "SPEC = 'spec'\n")
        write(self.root / "tools" / "other.py", "OTHER = 1\n")
        write(self.root / "tests" / "test_base.py", (
            "import sys\n"
            "from pathlib import Path\n"
            "import unittest\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))\n"
            "import base\n"
            "class T(unittest.TestCase):\n"
            "    def test_value(self):\n"
            "        self.assertEqual(base.VALUE, 1)\n"))
        write(self.root / "tests" / "test_chain.py", (
            "import importlib.util\n"
            "from pathlib import Path\n"
            "import unittest\n"
            "ROOT = Path(__file__).resolve().parents[1]\n"
            "spec = importlib.util.spec_from_file_location('chain', ROOT / 'tools' / 'chain.py')\n"
            "chain = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(chain)\n"
            "class T(unittest.TestCase):\n"
            "    def test_chain(self):\n"
            "        self.assertEqual(chain.CHAIN, 2)\n"))
        write(self.root / "tests" / "test_spec.py", (
            "import runpy\n"
            "from pathlib import Path\n"
            "import unittest\n"
            "ROOT = Path(__file__).resolve().parents[1]\n"
            "api = runpy.run_path(str(ROOT / 'tools' / 'spec_tool.py'))\n"
            "class T(unittest.TestCase):\n"
            "    def test_spec(self):\n"
            "        self.assertEqual(api['SPEC'], 'spec')\n"))
        write(self.root / "tests" / "test_nested.py", (
            "import subprocess\n"
            "import sys\n"
            "import unittest\n"
            "from pathlib import Path\n"
            "ROOT = Path(__file__).resolve().parents[1]\n"
            "class T(unittest.TestCase):\n"
            "    def test_nested(self):\n"
            f"        code = {NESTED_CODE!r}\n"
            "        proc = subprocess.run([sys.executable, '-B', '-c', code], cwd=ROOT)\n"
            "        self.assertEqual(proc.returncode, 0)\n"))
        write(self.root / "tests" / "test_other.py", (
            "import runpy\n"
            "from pathlib import Path\n"
            "import unittest\n"
            "ROOT = Path(__file__).resolve().parents[1]\n"
            "api = runpy.run_path(str(ROOT / 'tools/other.py'))\n"
            "class T(unittest.TestCase):\n"
            "    def test_other(self):\n"
            "        self.assertIn('OTHER', api)\n"))
        write(self.root / "tests" / "test_failing.py", (
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_fail(self):\n"
            "        self.fail('unrelated test must not run')\n"))
        self.git("add", ".")
        self.git("commit", "-q", "-m", "init")
        self.all_tests = [
            "tests/test_base.py",
            "tests/test_chain.py",
            "tests/test_failing.py",
            "tests/test_nested.py",
            "tests/test_other.py",
            "tests/test_spec.py",
        ]

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=True, env=_git_env())

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8",
             str(ROOT / "tools" / "affected.py"), "--root", str(self.root), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=False)

    def test_modified_source_selects_direct_and_transitive_tests(self):
        write(self.root / "tools" / "base.py", "VALUE = 2\n")
        report = affected.analyze_repo(self.root, base="HEAD")
        self.assertEqual(report["mode"], "affected")
        self.assertIsNone(report["reason"])
        self.assertEqual(report["changed_files"], ["tools/base.py"])
        self.assertEqual(report["tests"], ["tests/test_base.py", "tests/test_chain.py"])
        self.assertEqual(report["test_modules"], ["tests.test_base", "tests.test_chain"])
        explicit = affected.analyze_repo(self.root, changed_files=["tools/base.py"])
        self.assertEqual(explicit["tests"], report["tests"])

    def test_runpy_spec_and_nested_code_strings_are_tracked(self):
        write(self.root / "tools" / "spec_tool.py", "SPEC = 'changed'\n")
        report = affected.analyze_repo(self.root, base="HEAD")
        self.assertEqual(report["mode"], "affected")
        self.assertEqual(report["tests"], ["tests/test_nested.py", "tests/test_spec.py"])
        write(self.root / "tools" / "other.py", "OTHER = 2\n")
        other = affected.analyze_repo(self.root, changed_files=["tools/other.py"])
        self.assertEqual(other["tests"], ["tests/test_other.py"])

    def test_changed_and_untracked_tests_are_selected(self):
        write(self.root / "tests" / "test_base.py",
              (self.root / "tests" / "test_base.py").read_text(encoding="utf-8") + "# changed\n")
        report = affected.analyze_repo(self.root, base="HEAD")
        self.assertEqual(report["tests"], ["tests/test_base.py"])
        write(self.root / "tests" / "test_new.py",
              "import unittest\nclass T(unittest.TestCase):\n"
              "    def test_new(self):\n        self.assertTrue(1)\n")
        report = affected.analyze_repo(self.root, base="HEAD")
        self.assertEqual(report["tests"], ["tests/test_base.py", "tests/test_new.py"])
        self.assertIn("tests.test_new", report["test_modules"])

    def test_docs_only_change_selects_no_tests(self):
        write(self.root / "README.md", "# demo changed\n")
        report = affected.analyze_repo(self.root, base="HEAD")
        self.assertEqual(report["mode"], "affected")
        self.assertEqual(report["changed_files"], ["README.md"])
        self.assertEqual(report["tests"], [])
        self.assertEqual(report["test_modules"], [])

    def test_no_changes_falls_back_to_full(self):
        report = affected.analyze_repo(self.root, base="HEAD")
        self.assertEqual(report["mode"], "full")
        self.assertIn("no changes", report["reason"])
        self.assertEqual(report["tests"], self.all_tests)
        self.assertEqual(report["changed_files"], [])

    def test_unresolved_dynamic_import_falls_back_to_full(self):
        write(self.root / "tests" / "test_dynamic.py", (
            "import importlib\n"
            "import unittest\n"
            "module = importlib.import_module(str(object()))\n"
            "class T(unittest.TestCase):\n"
            "    def test_dynamic(self):\n"
            "        self.assertTrue(module)\n"))
        report = affected.analyze_repo(self.root, base="HEAD")
        self.assertEqual(report["mode"], "full")
        self.assertTrue(report["reason"].startswith("unresolved dependency:"))
        self.assertIn("dynamic import in tests/test_dynamic.py", report["unresolved"])
        self.assertEqual(report["tests"],
                         sorted(self.all_tests + ["tests/test_dynamic.py"]))

    def test_unknown_local_import_falls_back_to_full(self):
        write(self.root / "tests" / "test_missing.py", (
            "import unittest\n"
            "import missing_local_module\n"
            "class T(unittest.TestCase):\n"
            "    def test_missing(self):\n"
            "        self.assertTrue(missing_local_module)\n"))
        report = affected.analyze_repo(self.root, base="HEAD")
        self.assertEqual(report["mode"], "full")
        self.assertIn("unresolved import missing_local_module", report["reason"])

    def test_cli_json_text_and_run_only_affected(self):
        write(self.root / "tools" / "other.py", "OTHER = 2\n")
        proc = self.cli("--base", "HEAD", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["mode"], "affected")
        self.assertEqual(report["tests"], ["tests/test_other.py"])
        text = self.cli("--base", "HEAD")
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertEqual(text.stdout.strip().splitlines(), ["tests.test_other"])
        run = self.cli("--base", "HEAD", "--run", "--json")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        ran = json.loads(run.stdout)
        self.assertEqual(ran["ran"], ["tests.test_other"])
        self.assertEqual(ran["exit_code"], 0)
        self.assertEqual(ran["tests"], ["tests/test_other.py"])


class AffectedDeclaredDepsTests(unittest.TestCase):
    def test_declared_affected_deps_resolve_dynamic_loader(self):
        if not GIT:
            self.skipTest("git required")
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            def git(*args):
                subprocess.run(["git", "-C", str(root), *args], check=True,
                               capture_output=True, env=_git_env())
            git("init", "-q")
            git("config", "user.email", "tester@localhost")
            git("config", "user.name", "Test")
            write(root / "tools" / "base.py", "VALUE = 1\n")
            write(root / "tools" / "dynamic.py",
                  "# affected-deps: tools/base.py\n"
                  "import importlib.util\n"
                  "def load(path):\n"
                  "    return importlib.util.spec_from_file_location('x', path)\n"
                  "import base\n"
                  "VALUE = base.VALUE\n")
            write(root / "tests" / "test_dynamic.py",
                  "import sys\nfrom pathlib import Path\nimport unittest\n"
                  "sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))\n"
                  "import dynamic\n"
                  "class T(unittest.TestCase):\n"
                  "    def test_x(self): self.assertEqual(dynamic.VALUE, 1)\n")
            git("add", ".")
            git("commit", "-q", "-m", "init")
            write(root / "tools" / "base.py", "VALUE = 2\n")
            report = affected.analyze_repo(root, base="HEAD")
            self.assertEqual(report["mode"], "affected")
            self.assertEqual(report["tests"], ["tests/test_dynamic.py"])
            self.assertEqual(report["unresolved"], [])
            write(root / "tools" / "dynamic.py",
                  "# affected-deps: tools/missing.py\nimport base\nVALUE = base.VALUE\n")
            missing = affected.analyze_repo(root, base="HEAD")
            self.assertEqual(missing["mode"], "full")
            self.assertIn("affected-deps not found: tools/missing.py", missing["reason"])


class AffectedWithoutGitTests(unittest.TestCase):
    def test_without_git_falls_back_to_full_with_reason(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            write(root / "tests" / "test_a.py", "import unittest\n")
            env = {"GIT_CEILING_DIRECTORIES": str(root.parent)}
            # patch.dict clears and recreates the native environment on exit.
            # On Windows this loses empty Git config values for later child processes.
            with mock.patch.object(os, "environ", {**os.environ, **env}):
                report = affected.analyze_repo(root, base="HEAD")
            self.assertEqual(report["mode"], "full")
            self.assertTrue(report["reason"].startswith("git unavailable:"))
            self.assertEqual(report["tests"], ["tests/test_a.py"])
            self.assertEqual(report["test_modules"], ["tests.test_a"])

    def test_cli_without_git_outputs_full_json(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            write(root / "tests" / "test_a.py", "import unittest\n")
            env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(root.parent))
            proc = subprocess.run(
                [sys.executable, "-B", "-X", "utf8",
                 str(ROOT / "tools" / "affected.py"), "--root", str(root),
                 "--base", "HEAD", "--json"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                check=False, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["mode"], "full")
            self.assertTrue(report["reason"].startswith("git unavailable:"))
            self.assertEqual(report["tests"], ["tests/test_a.py"])


if __name__ == "__main__":
    unittest.main()
