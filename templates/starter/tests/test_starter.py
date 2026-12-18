"""Replace or extend these checks when the application is added."""
from pathlib import Path
import unittest


class StarterTest(unittest.TestCase):
    def test_map_and_verification_files(self):
        root = Path(__file__).resolve().parents[1]
        for rel in ("AGENTS.md", "hooks/verify.ps1", ".githooks/pre-commit"):
            with self.subTest(path=rel):
                self.assertTrue((root / rel).read_text(encoding="utf-8").strip())
        self.assertFalse(list((root / ".github/workflows").glob("*.y*ml")))
