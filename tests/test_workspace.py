import datetime
import runpy
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
api = runpy.run_path(str(ROOT / "tools/workspace.py"))


class WorkspaceTests(unittest.TestCase):
    def test_explicit_init_rejects_recursive_and_preserves_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp).resolve() / "template"
            src.mkdir()
            (src / "AGENTS.md").write_text("guide")
            with self.assertRaises(ValueError):
                api["initialize"](src / "nested", src)
            dest = src.parent / "empty folder"
            dest.mkdir()
            api["initialize"](dest, src)
            (dest / "AGENTS.md").write_text("mine")
            with self.assertRaises(ValueError):
                api["initialize"](dest, src)
            self.assertEqual((dest / "AGENTS.md").read_text(), "mine")

    def test_scoped_create(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            base, src = root / "projects", ROOT / "templates/starter"
            for bad in ["../other", "con", "com1", "aux", "c:/a", ".git", "a.b", ""]:
                with self.assertRaises(ValueError):
                    api["create"](bad, base, src)
            dest = api["create"]("sample-site", base, src)
            self.assertTrue((dest / "AGENTS.md").is_file())
            with self.assertRaises(ValueError):
                api["create"]("sample-site", base, src)
            with self.assertRaises(ValueError):
                api["create"]("a", Path("relative"), src)

    def test_route_and_audit(self):
        data = api["plan"]("Сайт магазина с анимацией, API заказов и деплоем")
        self.assertEqual(data["domains"], ["frontend", "motion", "backend", "devops"])
        self.assertEqual(data["model_calls"], 0)
        self.assertTrue(api["audit"](datetime.date(2099, 1, 1))["due"])

    def test_film_direction(self):
        plan = api["plan"]("Рекламный ролик с титрами")
        self.assertIn("domains/film.md", plan["checks"])
        self.assertEqual(plan["model_calls"], 0)

    def test_linked_path_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            check = api["check_path"]
            from unittest.mock import patch
            from types import SimpleNamespace
            with patch.object(Path, "lstat", return_value=SimpleNamespace(st_mode=0, st_file_attributes=1024)):
                with self.assertRaises(ValueError):
                    check(root / "a")
