"""Public interface and privacy regression checks."""
import json
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
summary = runpy.run_path(str(ROOT / "tools/feedback.py"))["summarize"]


class HachiTests(unittest.TestCase):
    def test_command_reference_covers_help(self):
        src = (ROOT / "tools/hachi.ps1").read_text(encoding="utf-8")
        guide = (ROOT / "GUIDE.html").read_text(encoding="utf-8")
        names = set(re.findall(r"^  hachi (\w+)", src, re.M))
        self.assertIn("feedback", names)
        self.assertIn("domain", names)
        for name in names | {"help", "export"}:
            self.assertIn("hachi " + name, guide)

    def test_only_exported_kit_enables_public_ci(self):
        workflows = set(path.name for path in (ROOT / ".github/workflows").glob("*.y*ml"))
        source = (ROOT / "scripts/export-kit.py").is_file()
        self.assertEqual(workflows, set() if source else {"orchestrate.yml"})
        self.assertFalse(list((ROOT / "templates/starter/.github/workflows").glob("*.y*ml")))

    def test_check_command_runs_tier_runner_help(self):
        pwsh = shutil.which("pwsh")
        if not pwsh:
            self.skipTest("PowerShell 7 required")
        proc = subprocess.run(
            [pwsh, "-NoProfile", "-File", str(ROOT / "tools/hachi.ps1"), "check", "--help"],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("--tier", proc.stdout)
        self.assertIn("tier_runner", proc.stdout)

    def test_skills_check_imports_without_tools_on_sys_path(self):
        code = ("import runpy, sys; "
                "sys.path = [p for p in sys.path if 'hachinosu' not in p.lower()]; "
                "runpy.run_path('tools/skills-check.py')")
        proc = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-c", code], cwd=ROOT,
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_summary_never_prints_untrusted_fields(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work).resolve()
            self.assertEqual(summary(folder)["records"], 0)
            row = dict(ts="now", session="abc", task="private", model="private", round=1,
                       tokens_in=1, tokens_out=2, gate="skip", outcome="done", usage_known=False)
            path = folder / "test.jsonl"
            path.write_text(json.dumps(row), encoding="utf-8")
            self.assertEqual(summary(folder), dict(schema=1, records=1, usage_unknown=1,
                             gates=dict(ok=0, skip=1, fail=0)))
            path.write_text('{"gate":"private"}', encoding="utf-8")
            with self.assertRaises(ValueError):
                summary(folder)
