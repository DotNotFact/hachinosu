import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "slop_gate.py"
GIT = shutil.which("git")


def _git_env():
    blocked = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX",
               "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"}
    return {k: v for k, v in os.environ.items() if k.upper() not in blocked}


@unittest.skipUnless(GIT, "git required")
class SlopGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

        def git(*args):
            proc = subprocess.run([GIT, *args], cwd=self.root, capture_output=True,
                                   text=True, encoding="utf-8", check=True, env=_git_env())
            return proc.stdout

        self.git = git
        git("init", "-q")
        git("config", "user.email", "test@localhost")
        git("config", "user.name", "Test")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_base.py").write_text("x = 1\n", encoding="utf-8")
        (self.root / "module.py").write_text("value = 1\n", encoding="utf-8")
        git("add", ".")
        git("commit", "-q", "-m", "base")
        self.base = git("rev-parse", "HEAD").strip()

    def run_tool(self, *extra, cwd=None):
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(TOOL), self.base, *extra],
            cwd=cwd or self.root, capture_output=True, text=True, encoding="utf-8", check=False)

    def test_clean_diff_passes(self):
        (self.root / "module.py").write_text("value = 2\n", encoding="utf-8")
        proc = self.run_tool()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["findings"], [])

    def test_detects_rules_and_untracked_and_waiver(self):
        (self.root / "module.py").write_text(
            "value = 1\nTODO fix\n# ... rest of code\n"
            "try:\n    x = 1\nexcept Exception:\n    pass\n"
            "@unittest.skip\nassert True\n", encoding="utf-8")
        (self.root / "untracked.py").write_text("# noqa\n", encoding="utf-8")
        proc = self.run_tool()
        self.assertEqual(proc.returncode, 1)
        findings = json.loads(proc.stdout)["findings"]
        rules = {finding["rule"] for finding in findings}
        self.assertTrue({"STUB", "ELISION", "EMPTY", "TEST_OFF", "SUPPRESS"} <= rules)
        self.assertTrue(any(f["path"] == "untracked.py" for f in findings))
        waivers = self.root / "waivers.json"
        waivers.write_text(json.dumps(["STUB:module.py", "SUPPRESS:untracked.py"]), encoding="utf-8")
        proc = self.run_tool(str(waivers))
        rules = {finding["rule"] for finding in json.loads(proc.stdout)["findings"]}
        self.assertNotIn("STUB", rules)
        self.assertNotIn("SUPPRESS", rules)

    def test_deleted_test_is_flagged(self):
        (self.root / "tests" / "test_base.py").unlink()
        proc = self.run_tool()
        self.assertEqual(proc.returncode, 1)
        findings = json.loads(proc.stdout)["findings"]
        self.assertEqual(findings, [{"rule": "TEST_DELETED", "path": "tests/test_base.py", "line": 0}])

    def test_invalid_base_is_gate_error(self):
        proc = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(TOOL), "not-a-commit"],
            cwd=self.root, capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(proc.returncode, 2)

    def test_subdirectory_finds_root_untracked_file(self):
        (self.root / "module.py").write_text("value = 1\nTODO fix\n", encoding="utf-8")
        (self.root / "sub").mkdir()
        (self.root / "root_untracked.py").write_text("# noqa\n", encoding="utf-8")
        proc = self.run_tool(cwd=self.root / "sub")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        findings = json.loads(proc.stdout)["findings"]
        paths = {(finding["path"], finding["rule"]) for finding in findings}
        self.assertIn(("root_untracked.py", "SUPPRESS"), paths)
        self.assertIn(("module.py", "STUB"), paths)

    def test_invalid_waivers_are_gate_errors_without_traceback(self):
        waivers = self.root / "waivers.json"
        for payload in ("null", "123", '"text"', '{"a": 1}', "[1]", '["ok", null]'):
            with self.subTest(payload=payload):
                waivers.write_text(payload, encoding="utf-8")
                proc = self.run_tool(str(waivers))
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertNotIn("Traceback", proc.stdout)
                self.assertIn("gate error", proc.stderr)

    def test_own_source_and_test_are_not_flagged(self):
        (self.root / "tools").mkdir()
        shutil.copyfile(ROOT / "tools" / "slop_gate.py", self.root / "tools" / "slop_gate.py")
        shutil.copyfile(ROOT / "tests" / "test_slop_gate.py", self.root / "tests" / "test_slop_gate.py")
        (self.root / "real_problem.py").write_text("value = 1\nTODO fix\n", encoding="utf-8")
        proc = self.run_tool()
        self.assertEqual(proc.returncode, 1, proc.stderr)
        findings = json.loads(proc.stdout)["findings"]
        self.assertEqual(findings, [{"rule": "STUB", "path": "real_problem.py", "line": 2}])

    def test_skip_unless_is_not_flagged(self):
        target = self.root / "tests" / "test_conditional.py"
        target.write_text('@unittest.skipUnless(True, "condition")\ndef test_x(): pass\n',
                           encoding="utf-8")
        proc = self.run_tool()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        target.write_text("@unittest.skip\ndef test_x(): pass\n", encoding="utf-8")
        proc = self.run_tool()
        self.assertEqual(proc.returncode, 1, proc.stderr)
        findings = json.loads(proc.stdout)["findings"]
        self.assertEqual(findings, [{"rule": "TEST_OFF", "path": "tests/test_conditional.py", "line": 1}])


if __name__ == "__main__":
    unittest.main()
