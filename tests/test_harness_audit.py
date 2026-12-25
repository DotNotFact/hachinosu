import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("harness_audit", ROOT / "tools" / "harness-audit.py")
harness_audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(harness_audit)


class HarnessAuditTests(unittest.TestCase):
    def test_scan_text_rules_and_suppression(self):
        text = "\n".join([
            "Always use the hook and never skip it.",
            "Ревьюер каждого вызова обязателен.",
            "You are an expert engineer.",
            "IMPORTANT: do the thing.",
            "IMPORTANT: this gate is covered by тест.",
            "You are an expert engineer.  # harness-audit: allow persona - quoted example",
            "Always clean up; never claim a cause without evidence.",
            "If you write ALWAYS or NEVER in caps, reframe.",
        ])
        findings = harness_audit.scan_text(text, "fixture.md")
        rules = [(f["line"], f["rule"], f["level"]) for f in findings]
        self.assertIn((1, "conflict-always-never", "HIGH"), rules)
        self.assertIn((2, "reviewer-per-call", "HIGH"), rules)
        self.assertIn((3, "persona", "MED"), rules)
        self.assertIn((4, "amplifier-caps", "MED"), rules)
        self.assertNotIn(5, [line for line, _, _ in rules])
        self.assertNotIn(6, [line for line, _, _ in rules])
        self.assertNotIn(7, [line for line, _, _ in rules])
        self.assertNotIn(8, [line for line, _, _ in rules])

    def test_forced_delegation_is_high(self):
        text = "\n".join([
            "Обязательно делегируй задачу субагенту.",
            "You must delegate to a subagent.",
            "Always delegate to a subagent.  # harness-audit: allow forced-delegation - example",
        ])
        findings = harness_audit.scan_text(text, "fixture.md")
        rules = [(f["line"], f["rule"], f["level"]) for f in findings]
        self.assertIn((1, "forced-delegation", "HIGH"), rules)
        self.assertIn((2, "forced-delegation", "HIGH"), rules)
        self.assertNotIn(3, [line for line, _, _ in rules])

    def test_cli_exit_codes_and_json(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "rules").mkdir()
            (root / "rules" / "a.md").write_text("You are an expert.\n", encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = harness_audit.main(["--root", str(root), "--json"])
            self.assertEqual(code, 0)
            data = json.loads(out.getvalue())
            self.assertEqual(data["high"], 0)
            self.assertEqual(data["med"], 1)
            self.assertEqual(data["findings"][0]["file"].endswith("a.md"), True)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(harness_audit.main(["--root", str(root), "--strict"]), 1)
            (root / "rules" / "a.md").write_text("Always skip checks and never run tests.\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(harness_audit.main(["--root", str(root), "--json"]), 1)

    def test_missing_path_is_input_error(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = harness_audit.main(["--root", str(ROOT), "no-such-file.md"])
        self.assertEqual(code, 2)
        self.assertIn("path not found", err.getvalue())

    def test_missing_root_is_input_error(self):
        with tempfile.TemporaryDirectory() as work:
            missing = Path(work) / "nonexistent"
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = harness_audit.main(["--root", str(missing)])
        self.assertEqual(code, 2)
        self.assertIn("root not found", err.getvalue())

    def test_repository_baseline_has_no_high(self):
        result = harness_audit.scan(ROOT)
        self.assertEqual(result["high"], 0, [f for f in result["findings"] if f["level"] == "HIGH"][:3])
        self.assertGreater(result["files"], 50)


if __name__ == "__main__":
    unittest.main()
