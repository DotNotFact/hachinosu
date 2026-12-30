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
    def test_update_preview_apply_and_recover_exact_bytes(self):
        from unittest.mock import patch
        import os
        import hashlib
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proj = api["create"]("sample", root, ROOT / "templates/starter", "core")
            spec = root / "risks.json"
            spec.write_text('{"risks":["film"]}')
            args = ["update", str(proj), str(spec)]
            extra = proj / ".agents/notes.txt"
            extra.write_bytes(b"personal")
            lock = proj / ".hachi/lock.json"
            old = json.loads(lock.read_bytes())
            version = proj / ".hachi/VERSION"
            version.write_bytes(b"old\r\n")
            old["files"][".hachi/VERSION"] = hashlib.sha256(b"old\n").hexdigest()
            lock.write_text(json.dumps(old))

            def snapshot():
                return {p.relative_to(proj).as_posix(): p.read_bytes() for p in proj.rglob("*")
                        if p.is_file() and "local" not in p.relative_to(proj).parts}

            before = snapshot()
            plan = self.run_workspace(args)
            self.assertIn(".hachi/VERSION", plan["change"])
            self.assertIn(".agents/skills/motion-craft-lite/SKILL.md", plan["add"])
            self.assertIn(".agents/skills/grill-me/SKILL.md", plan["obsolete"])
            self.assertEqual(before, snapshot())
            self.assertFalse((proj / "local").exists())
            apply = args + ["apply", plan["token"]]
            replace = os.replace
            calls = []

            def interrupt(src, dst):
                calls.append(dst)
                if len(calls) == 3:
                    raise OSError("interrupted")
                return replace(src, dst)

            with patch("os.replace", interrupt), self.assertRaisesRegex(OSError, "interrupted"):
                self.run_workspace(apply)
            self.assertGreater(len(calls), 3)
            self.assertEqual(before, snapshot())
            def terminate(src, dst):
                if Path(dst) == lock:
                    raise SystemExit(25)
                return replace(src, dst)

            with patch("os.replace", terminate), self.assertRaises(SystemExit):
                self.run_workspace(apply)
            self.assertNotEqual(before, snapshot())
            with self.assertRaisesRegex(ValueError, "pending"):
                self.run_workspace(args)
            self.run_workspace(["rollback", str(proj), "pending"])
            self.assertEqual(before, snapshot())
            result = self.run_workspace(apply)
            self.assertEqual(extra.read_bytes(), b"personal")
            self.assertFalse((proj / plan["obsolete"][0]).exists())
            self.assertEqual(self.run_workspace(args)["status"], "current")
            runpy.run_path(str(proj / "tests/test_starter.py"))["StarterTest"]().test_portable_skill_pack()
            rollback = ["rollback", str(proj), result["backup"]]
            updated = version.read_bytes()
            version.write_bytes(b"edited afterwards")
            edited = snapshot()
            with self.assertRaisesRegex(ValueError, "changed since update"):
                self.run_workspace(rollback)
            self.assertEqual(edited, snapshot())
            version.write_bytes(updated)
            self.run_workspace(rollback)
            self.assertEqual(before, snapshot())

    def run_workspace(self, args):
        from contextlib import redirect_stdout
        from io import StringIO
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(api["main"](args), 0)
        return json.loads(out.getvalue())

    def test_update_rejects_conflict_stale_preview_and_untrusted_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proj = api["create"]("sample", root, ROOT / "templates/starter")
            spec = root / "risks.json"
            spec.write_text('{"risks":["film"]}')
            args = ["update", str(proj), str(spec)]
            plan = self.run_workspace(args)
            modified = proj / plan["obsolete"][0]
            modified.write_bytes(b"local")
            self.assertIn(plan["obsolete"][0], self.run_workspace(args)["conflict"])
            with self.assertRaises(ValueError):
                self.run_workspace(args + ["apply", plan["token"]])
            self.assertEqual(modified.read_bytes(), b"local")
            lock = proj / ".hachi/lock.json"
            data = json.loads(lock.read_bytes())
            data["files"]["../../outside"] = "0" * 64
            lock.write_text(json.dumps(data))
            for bad in (args, ["rollback", str(proj), "../outside"]):
                with self.assertRaises(ValueError):
                    self.run_workspace(bad)

    def test_auto_without_risks_requests_interview_before_writing(self):
        from contextlib import redirect_stdout
        from io import StringIO
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "not created"
            for args in (["pack"], ["init", str(dest), "auto"], ["new", "sample", "auto"]):
                out = StringIO()
                with redirect_stdout(out):
                    self.assertEqual(api["main"](args), 0 if args == ["pack"] else 2)
                self.assertEqual(json.loads(out.getvalue())["status"], "needs_interview")
            self.assertFalse(dest.exists())

    def test_adaptive_selection_explains_mixed_work(self):
        select = api["selection"]
        site = select({"risks": ["frontend"]})
        cli = select({"risks": ["cli"]})
        film = select({"risks": ["film"]})
        self.assertIn("frontend-design", site["skills"])
        self.assertNotIn("frontend-design", cli["skills"])
        self.assertIn("rules/bash.md", cli["resources"])
        self.assertIn("agents/motion-critic.md", film["resources"])
        self.assertIn("evidence-first", film["skills"])
        mixed = select({"risks": ["film", "frontend"], "include": ["pdf"],
                        "exclude": ["web-design-guidelines"]})
        self.assertIn("pdf", mixed["skills"])
        self.assertIn("motion-craft-lite", mixed["skills"])
        self.assertNotIn("web-design-guidelines", mixed["skills"])
        self.assertEqual(mixed["reasons"]["frontend-design"], ["frontend"])
        for bad in ({"risks": ["unknown"]}, {"risks": "film"}, {"risks": []},
                    {"risks": ["film"], "exclude": ["motion-craft-lite"]},
                    {"risks": ["film"], "exclude": ["claims-check"]},
                    {"risks": ["cli"], "include": ["../private"]},
                    {"risks": ["cli"], "extra": ["pdf"]}):
            with self.assertRaises(ValueError):
                select(bad)

    def test_auto_snapshot_is_portable_and_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            spec = base / "private brief.json"
            spec.write_text('{"risks":["film","cli"]}', encoding="utf-8")
            profile = api["parse_profile"](["auto", str(spec)])
            self.assertEqual(list(base.iterdir()), [spec])
            dest = api["create"]("sample", base, ROOT / "templates/starter", profile)
            lock = (dest / ".hachi/lock.json").read_text(encoding="utf-8")
            self.assertNotIn("private brief", lock)
            self.assertEqual(json.loads(lock)["skills"], profile["skills"])
            self.assertTrue((dest / ".hachi/domains/film.md").is_file())
            self.assertFalse((dest / ".agents/skills/frontend-design").exists())
            moved = dest.rename(base / "portable copy")
            runpy.run_path(str(moved / "tests/test_starter.py"))["StarterTest"]().test_portable_skill_pack()

    def test_pasted_multiline_requests(self):
        plan = api["plan"]("БАЗА   данных, откат\tверсии, рекламное\nвидео")
        self.assertIn("backend", plan["domains"])
        self.assertIn("devops", plan["domains"])
        self.assertIn("domains/film.md", plan["checks"])

    def test_explicit_init_rejects_recursive_and_preserves_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp).resolve() / "template"
            for rel in api["STARTER"]:
                (src / rel).parent.mkdir(parents=True, exist_ok=True)
                (src / rel).write_text("guide")
            (src / "docs/private.txt").write_text("local notes")
            (src / ".agents").mkdir(exist_ok=True)
            (src / ".agents/local.txt").write_text("local settings")
            with self.assertRaises(ValueError):
                api["initialize"](src / "nested", src)
            dest = src.parent / "empty folder"
            dest.mkdir()
            api["initialize"](dest, src)
            self.assertFalse((dest / "docs/private.txt").exists())
            self.assertFalse((dest / ".agents/local.txt").exists())
            (src / "hooks/verify.ps1").unlink()
            with self.assertRaisesRegex(ValueError, "starter unavailable"):
                api["initialize"](src.parent / "partial", src, profile="minimal")
            self.assertFalse((src.parent / "partial").exists())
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
            visible = root / "visible-only"
            shutil.copytree(dest, visible, ignore=shutil.ignore_patterns(".*"))
            case = runpy.run_path(str(visible / "tests/test_starter.py"))["StarterTest"]()
            with self.assertRaisesRegex(AssertionError, "Copy .agents"):
                case.test_portable_skill_pack()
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
            self.assertEqual(len(lock["skills"]), 60)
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
