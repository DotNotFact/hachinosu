import datetime
import json
import runpy
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
api = runpy.run_path(str(ROOT / "tools/workspace.py"))


class WorkspaceTests(unittest.TestCase):
    def test_pasted_multiline_requests(self):
        plan = api["plan"]("БАЗА   данных, откат\tверсии, рекламное\nвидео")
        self.assertIn("backend", plan["domains"])
        self.assertIn("devops", plan["domains"])
        self.assertIn("domains/film.md", plan["checks"])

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
            lock = json.loads((dest / ".hachi/lock.json").read_text(encoding="utf-8"))
            self.assertEqual(set(lock["skills"]), api["CORE"])
            self.assertTrue((dest / ".agents/skills/grill-me/evals.md").is_file())
            with self.assertRaises(ValueError):
                api["create"]("sample-site", base, src)
            with self.assertRaises(ValueError):
                api["create"]("a", Path("relative"), src)

    def test_move_full_pack_and_detect_changed_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            dest = api["create"]("app", root, ROOT / "templates/starter", "full")
            copy = root / "moved app"
            shutil.copytree(dest, copy)
            lock = json.loads((copy / ".hachi/lock.json").read_text(encoding="utf-8"))
            self.assertGreaterEqual(len(lock["skills"]), 59)
            self.assertTrue((copy / ".hachi/agents/conductor.md").is_file())
            case = runpy.run_path(str(copy / "tests/test_starter.py"))["StarterTest"]()
            case.test_portable_skill_pack()
            (copy / ".agents/skills/review/SKILL.md").write_text("changed")
            with self.assertRaises(AssertionError):
                case.test_portable_skill_pack()

    def test_minimal_and_unknown_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            src = ROOT / "templates/starter"
            self.assertFalse((api["create"]("demo", root, src, "minimal") / ".agents").exists())
            with self.assertRaises(ValueError):
                api["create"]("bad", root, src, "unknown")
            self.assertFalse((root / "bad").exists())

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
