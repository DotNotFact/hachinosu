"""Audit every local evaluation case including sets outside the portable kit."""
from pathlib import Path
import runpy
import unittest

ROOT = Path(__file__).resolve().parents[1]
parse = runpy.run_path(str(ROOT / "tools/eval-run.py"))["parse_cases"]


class InventoryTests(unittest.TestCase):
    def test_complete_distinct_contracts(self):
        seen = {}
        skills = [d for d in (ROOT / "skills").iterdir() if d.is_dir()]
        self.assertTrue(skills)
        for directory in skills:
            cases = parse((directory / "evals.md").read_text(encoding="utf-8"))
            with self.subTest(skill=directory.name):
                self.assertGreaterEqual(len(cases), 2)
                self.assertEqual(len(cases), len({c["n"] for c in cases}))
                for case in cases:
                    for part in ("prompt", "expected", "fail"):
                        self.assertTrue(" ".join(case[part]).strip(), (case["n"], part))
                    key = " ".join(" ".join(case["prompt"]).casefold().split())
                    self.assertFalse(key in seen, (directory.name, case["n"], seen.get(key)))
                    seen[key] = (directory.name, case["n"])
