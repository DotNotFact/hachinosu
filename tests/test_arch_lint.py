import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import arch_lint


class ArchLintTests(unittest.TestCase):
    def test_clean_fixture_passes(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "tools").mkdir()
            (root / "tools" / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
            (root / "tools" / "good.py").write_text(
                "import json\nimport helper\nprint(json.dumps({'a': helper.VALUE}))\n",
                encoding="utf-8")
            report = arch_lint.lint(root)
        self.assertEqual(report["files"], 2)
        self.assertEqual(report["findings"], [])

    def test_detects_forbidden_imports_and_calls(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "tools").mkdir()
            (root / "tools" / "bad.py").write_text(
                "import requests\n"
                "from tests import helper\n"
                "from skills import review\n"
                "import os, subprocess\n"
                "subprocess.run(['x'], " + "she" + "ll=True)\n"
                "os." + "system('x')\n",
                encoding="utf-8")
            (root / "tools" / "broken.py").write_text("def (:\n", encoding="utf-8")
            report = arch_lint.lint(root)
        rules = {finding["rule"] for finding in report["findings"]}
        self.assertTrue({"non-stdlib-import", "tools-import-tests", "forbidden-import",
                         "shell-true", "forbidden-call", "parse-error"} <= rules)
        self.assertTrue(all(finding["file"] for finding in report["findings"]))

    def test_cli_json_and_exit_code(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "tools").mkdir()
            (root / "tools" / "bad.py").write_text("import requests\n", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(ROOT / "tools" / "arch_lint.py"),
                 "--root", str(root), "--json"],
                capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(proc.returncode, 1)
            data = json.loads(proc.stdout)
            self.assertEqual(data["findings"][0]["rule"], "non-stdlib-import")


if __name__ == "__main__":
    unittest.main()
