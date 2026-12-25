"""Replace or extend these checks when the application is added."""
from pathlib import Path
import unittest
import hashlib
import json


class StarterTest(unittest.TestCase):
    def test_portable_skill_pack(self):
        root = Path(__file__).resolve().parents[1]
        lock = root / ".hachi/lock.json"
        if not lock.exists():
            guide = (root / "AGENTS.md").read_text(encoding="utf-8")
            self.assertNotIn("\nHachinosu profile: ", guide, "Copy .agents and .hachi with the project")
            self.assertFalse((root / ".hachi/VERSION").exists(), "Missing project skill lock")
            return
        self.assertEqual(lock.resolve(), lock)
        data = json.loads(lock.read_text(encoding="utf-8"))
        for name, digest in data["files"].items():
            path = root / name
            self.assertTrue(path.resolve().is_relative_to(root) and path.resolve() == path, name)
            body = path.read_text(encoding="utf-8").encode()
            self.assertEqual(hashlib.sha256(body).hexdigest(), digest, name)

    def test_map_and_verification_files(self):
        root = Path(__file__).resolve().parents[1]
        for rel in ("AGENTS.md", "hooks/verify.ps1", ".githooks/pre-commit"):
            with self.subTest(path=rel):
                self.assertTrue((root / rel).read_text(encoding="utf-8").strip())
        self.assertFalse(list((root / ".github/workflows").glob("*.y*ml")))
