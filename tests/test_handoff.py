import copy
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "handoff.py"
spec = importlib.util.spec_from_file_location("handoff", TOOL)
handoff = importlib.util.module_from_spec(spec)
spec.loader.exec_module(handoff)

SAMPLE = {
    "schema": 1,
    "created_at": "2026-12-25T10:00:00Z",
    "goal": "Finish HN-12",
    "status": "in_progress",
    "done": ["Implemented validation"],
    "in_progress": ["Docs"],
    "next": ["Run tests"],
    "decisions": ["Default budgets 32768/65536/8192/0.70"],
    "constraints": ["Only relative safe paths"],
    "exact_identifiers": ["tools/handoff.py", "commit 488b5c1"],
    "unverified": ["CLI on another host"],
    "files": ["tools/handoff.py", "tests/test_handoff.py"],
    "budgets": {
        "working_budget": 32768,
        "hard_cap": 65536,
        "output_reserve": 8192,
        "compact_at": 0.70,
    },
}


class HandoffTests(unittest.TestCase):
    def test_budgets_defaults_and_validation(self):
        self.assertEqual(handoff.validate_budgets(), {
            "working_budget": 32768, "hard_cap": 65536,
            "output_reserve": 8192, "compact_at": 0.70})
        self.assertEqual(handoff.validate_budgets({"compact_at": 0.5}), {
            "working_budget": 32768, "hard_cap": 65536,
            "output_reserve": 8192, "compact_at": 0.5})
        custom = handoff.validate_budgets({
            "working_budget": 4096, "hard_cap": 8192,
            "output_reserve": 1024, "compact_at": 0.5})
        self.assertEqual(custom, {
            "working_budget": 4096, "hard_cap": 8192,
            "output_reserve": 1024, "compact_at": 0.5})
        invalid = [
            {"working_budget": 0},
            {"working_budget": -1},
            {"working_budget": 70000},
            {"hard_cap": 30000},
            {"working_budget": 4096, "hard_cap": 8192, "output_reserve": 4096},
            {"working_budget": 4096, "hard_cap": 8192, "output_reserve": -1},
            {"output_reserve": 32768},
            {"output_reserve": 40000},
            {"compact_at": 0},
            {"compact_at": 1},
            {"compact_at": 1.1},
            {"compact_at": -0.1},
            {"compact_at": True},
            {"compact_at": "0.7"},
            {"working_budget": 32768.0},
            {"working_budget": True},
            {"hard_cap": "65536"},
            {"unknown": 1},
            "not-a-dict",
            ["not", "a", "dict"],
        ]
        for budgets in invalid:
            with self.subTest(budgets=budgets):
                with self.assertRaises(ValueError):
                    handoff.validate_budgets(budgets)

    def test_make_handoff_defaults_and_roundtrip(self):
        made = handoff.make_handoff({"goal": "Demo"}, now="2026-12-25T00:00:00Z")
        self.assertEqual(made["schema"], 1)
        self.assertEqual(made["created_at"], "2026-12-25T00:00:00Z")
        self.assertEqual(made["goal"], "Demo")
        self.assertEqual(made["status"], "in_progress")
        for name in handoff.LIST_FIELDS:
            self.assertEqual(made[name], [])
        self.assertEqual(made["budgets"], handoff.DEFAULT_BUDGETS)
        self.assertNotIn("source_checkpoint", made)
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            written = handoff.write_handoff(
                "state/handoff.json",
                {"goal": "Demo", "files": ["tools\\handoff.py"],
                 "source_checkpoint": "state\\checkpoints\\run-1"},
                root=root, now="2026-12-25T00:00:00Z")
            target = root / "state" / "handoff.json"
            self.assertTrue(target.is_file())
            self.assertEqual(written["files"], ["tools/handoff.py"])
            self.assertEqual(written["source_checkpoint"], "state/checkpoints/run-1")
            self.assertEqual(handoff.load_handoff(target), written)
            self.assertEqual(sorted(p.name for p in target.parent.iterdir()), ["handoff.json"])
            self.assertTrue(target.read_text(encoding="utf-8").endswith("\n"))
            updated = handoff.write_handoff(
                "state/handoff.json", {"goal": "Updated", "done": ["step"]}, root=root,
                now="2026-12-25T01:00:00Z")
            self.assertEqual(updated["goal"], "Updated")
            self.assertEqual(updated["done"], ["step"])
            self.assertEqual(handoff.load_handoff(target)["goal"], "Updated")
            self.assertEqual(sorted(p.name for p in target.parent.iterdir()), ["handoff.json"])
            direct = handoff.write_handoff(root / "direct.json", SAMPLE)
            self.assertEqual(handoff.load_handoff(root / "direct.json"), direct)
            self.assertEqual(direct["files"], SAMPLE["files"])

    def test_unsafe_paths_and_invalid_fields_are_rejected(self):
        unsafe_paths = [
            "../x", "/abs/x", "\\abs\\x", "C:/x", "C:\\x", "\\\\server\\share\\x",
            "tools/../x", "tools/./x", "tools//x", "", "   ", "tools/x.py:1",
            "tools/*.py", "tools/x.py ", "tools/x.", "a/b/", "tools/x.py\x00",
        ]
        for unsafe in unsafe_paths:
            with self.subTest(unsafe=unsafe):
                with self.assertRaises(ValueError):
                    handoff.validate_handoff({**SAMPLE, "files": [unsafe]})
                with self.assertRaises(ValueError):
                    handoff.validate_handoff({**SAMPLE, "source_checkpoint": unsafe})
        safe = handoff.validate_handoff({**copy.deepcopy(SAMPLE), "files": ["a\\b\\c.py"]})
        self.assertEqual(safe["files"], ["a/b/c.py"])
        invalid = []
        invalid.append([])
        invalid.append({**copy.deepcopy(SAMPLE), "extra": True})
        for name in handoff.REQUIRED_FIELDS:
            broken = copy.deepcopy(SAMPLE)
            del broken[name]
            invalid.append(broken)
        for schema in (2, True, "1", 0):
            invalid.append({**copy.deepcopy(SAMPLE), "schema": schema})
        for created_at in ("", "not a date", 123, None):
            invalid.append({**copy.deepcopy(SAMPLE), "created_at": created_at})
        for goal in ("", "   ", 7, None):
            invalid.append({**copy.deepcopy(SAMPLE), "goal": goal})
        for status in ("", "   ", 7, None):
            invalid.append({**copy.deepcopy(SAMPLE), "status": status})
        for name in handoff.LIST_FIELDS:
            invalid.append({**copy.deepcopy(SAMPLE), name: "not-a-list"})
            invalid.append({**copy.deepcopy(SAMPLE), name: [1]})
            invalid.append({**copy.deepcopy(SAMPLE), name: [""]})
            invalid.append({**copy.deepcopy(SAMPLE), name: ["   "]})
        invalid.append({**copy.deepcopy(SAMPLE), "budgets": {"unknown": 1}})
        invalid.append({**copy.deepcopy(SAMPLE), "files": "tools/handoff.py"})
        for payload in invalid:
            with self.subTest(payload=str(payload)[:80]):
                with self.assertRaises(ValueError):
                    handoff.validate_handoff(payload)
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "broken.json"
            path.write_text("{broken", encoding="utf-8")
            with self.assertRaises(ValueError):
                handoff.load_handoff(path)

    def test_summarize_handoff_markdown(self):
        text = handoff.summarize_handoff(SAMPLE)
        self.assertIn("# Handoff: Finish HN-12 · 2026-12-25T10:00:00Z", text)
        for heading in ("## Goal", "## Status", "## Done", "## In progress", "## Next",
                         "## Decisions", "## Constraints", "## Exact identifiers",
                         "## Unverified (не проверено)", "## Files", "## Budgets"):
            self.assertIn(heading, text)
        for item in ("Implemented validation", "Docs", "Run tests",
                     "Default budgets 32768/65536/8192/0.70",
                     "Only relative safe paths", "tools/handoff.py",
                     "CLI on another host", "tests/test_handoff.py"):
            self.assertIn(item, text)
        self.assertIn("- working_budget: 32768", text)
        self.assertIn("- hard_cap: 65536", text)
        self.assertIn("- output_reserve: 8192", text)
        self.assertIn("- compact_at: 0.7", text)
        self.assertNotIn("## Source checkpoint", text)
        with_source = handoff.summarize_handoff({**SAMPLE, "source_checkpoint": "state/cp"})
        self.assertIn("## Source checkpoint", with_source)
        self.assertIn("- state/cp", with_source)
        empty = handoff.summarize_handoff({**SAMPLE, "done": []})
        self.assertIn("- (пусто)", empty)
        with self.assertRaises(ValueError):
            handoff.summarize_handoff({**SAMPLE, "goal": ""})

    def test_cli_write_read_validate_summarize(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            write = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(TOOL), "write",
                 "handoff.json", "--root", str(root), "--goal", "CLI goal",
                 "--status", "done", "--done", "a", "--next", "b",
                 "--files", "tools\\handoff.py", "--compact-at", "0.5", "--json"],
                capture_output=True, text=True, encoding="utf-8",
                cwd=str(ROOT), check=False)
            self.assertEqual(write.returncode, 0, write.stderr)
            written = json.loads(write.stdout)
            self.assertEqual(written["goal"], "CLI goal")
            self.assertEqual(written["status"], "done")
            self.assertEqual(written["done"], ["a"])
            self.assertEqual(written["next"], ["b"])
            self.assertEqual(written["files"], ["tools/handoff.py"])
            self.assertEqual(written["budgets"], {
                "working_budget": 32768, "hard_cap": 65536,
                "output_reserve": 8192, "compact_at": 0.5})
            target = root / "handoff.json"
            self.assertTrue(target.is_file())
            read = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(TOOL), "read", str(target), "--json"],
                capture_output=True, text=True, encoding="utf-8",
                cwd=str(ROOT), check=False)
            self.assertEqual(read.returncode, 0, read.stderr)
            self.assertEqual(json.loads(read.stdout), written)
            validate = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(TOOL), "validate", str(target), "--json"],
                capture_output=True, text=True, encoding="utf-8",
                cwd=str(ROOT), check=False)
            self.assertEqual(validate.returncode, 0, validate.stderr)
            validated = json.loads(validate.stdout)
            self.assertTrue(validated["valid"])
            self.assertEqual(validated["budgets"], written["budgets"])
            summary = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(TOOL), "summarize", str(target)],
                capture_output=True, text=True, encoding="utf-8",
                cwd=str(ROOT), check=False)
            self.assertEqual(summary.returncode, 0, summary.stderr)
            self.assertIn("# Handoff: CLI goal", summary.stdout)
            self.assertIn("## Next", summary.stdout)
            summary_json = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(TOOL), "summarize", str(target), "--json"],
                capture_output=True, text=True, encoding="utf-8",
                cwd=str(ROOT), check=False)
            self.assertEqual(summary_json.returncode, 0, summary_json.stderr)
            self.assertEqual(json.loads(summary_json.stdout), written)
            source = root / "input.json"
            source.write_text(json.dumps({
                "goal": "From JSON", "status": "blocked", "next": ["step 1"],
                "budgets": {"working_budget": 4096, "hard_cap": 8192,
                             "output_reserve": 1024, "compact_at": 0.5},
            }), encoding="utf-8")
            from_input = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(TOOL), "write",
                 "from-input.json", "--root", str(root), "--input", str(source), "--json"],
                capture_output=True, text=True, encoding="utf-8",
                cwd=str(ROOT), check=False)
            self.assertEqual(from_input.returncode, 0, from_input.stderr)
            parsed = json.loads(from_input.stdout)
            self.assertEqual(parsed["goal"], "From JSON")
            self.assertEqual(parsed["status"], "blocked")
            self.assertEqual(parsed["next"], ["step 1"])
            self.assertEqual(parsed["budgets"]["working_budget"], 4096)
            bad_write = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(TOOL), "write",
                 "bad.json", "--root", str(root), "--goal", "Bad paths",
                 "--files", "../secret.txt", "--json"],
                capture_output=True, text=True, encoding="utf-8",
                cwd=str(ROOT), check=False)
            self.assertEqual(bad_write.returncode, 1)
            self.assertEqual(bad_write.stdout, "")
            self.assertIn("handoff failed: ValueError", bad_write.stderr)
            self.assertNotIn("Traceback", bad_write.stderr)
            self.assertFalse((root / "bad.json").exists())
            invalid_file = root / "invalid.json"
            invalid_file.write_text(json.dumps({**SAMPLE, "schema": 2}), encoding="utf-8")
            bad_validate = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(TOOL), "validate", str(invalid_file)],
                capture_output=True, text=True, encoding="utf-8",
                cwd=str(ROOT), check=False)
            self.assertEqual(bad_validate.returncode, 1)
            self.assertEqual(bad_validate.stdout, "")
            self.assertIn("handoff failed: ValueError", bad_validate.stderr)
            self.assertNotIn("Traceback", bad_validate.stderr)
            broken_file = root / "broken.json"
            broken_file.write_text("{broken", encoding="utf-8")
            broken = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(TOOL), "read", str(broken_file)],
                capture_output=True, text=True, encoding="utf-8",
                cwd=str(ROOT), check=False)
            self.assertEqual(broken.returncode, 2)
            self.assertIn("handoff failed: JSONDecodeError", broken.stderr)
            self.assertNotIn("Traceback", broken.stderr)


if __name__ == "__main__":
    unittest.main()
