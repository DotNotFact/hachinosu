import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import pipeline as p
import autoapply as a
import console_panel
sys.path.pop(0)


class ApplyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.source = self.root / "tools/skill_text.py"
        self.source.parent.mkdir()
        self.initial = b'def normalize(s):\r\n    return s.strip()\r\n'
        self.source.write_bytes(self.initial)
        self.spec = dict(path="tools/skill_text.py", function="normalize", goal="normalize",
                         examples=[["a   b", "a b"], ["x", "x"]], holdout=[[" a\tb ", "a b"], ["", ""]])
        self.proposed = a.candidate(self.initial, self.spec, "' '.join(s.split())")
        self.record = self.root / "change.json"
        self.supervisor = p.Supervisor(1, "test", "local")
        self.supervisor.check = lambda: None

    def promote(self):
        a.promote(self.supervisor, self.root, self.spec, self.initial, self.proposed, self.record, p.put)

    def test_strict_improvement_and_reversible_bytes(self):
        self.promote()
        self.assertEqual(self.source.read_bytes(), self.proposed)
        self.assertIn(b"\r\n", self.proposed)
        a.revert(self.root, self.record, p.get, p.put)
        self.assertEqual(self.source.read_bytes(), self.initial)

    def test_cancel_after_write_restores_exact_input(self):
        def stop():
            if self.source.read_bytes() != self.initial:
                raise p.Cancelled()
        self.supervisor.check = stop
        with self.assertRaises(p.Cancelled):
            self.promote()
        self.assertEqual(self.source.read_bytes(), self.initial)
        self.assertEqual(p.get(self.record)["state"], "reverted")

    def test_reject_stale_or_failed_and_unsafe(self):
        self.source.write_bytes(b"other work")
        with self.assertRaises(ValueError):
            self.promote()
        self.assertEqual(self.source.read_bytes(), b"other work")
        for code in ["open('data')", "s.__class__", "s.replace('', 'xx')", "s*999999",
                     "s\nprint(1)", "s.strip() or f()", "re.findall('.*',s)"]:
            with self.assertRaises((ValueError, SyntaxError)):
                a.candidate(self.initial, self.spec, code)
        self.source.write_bytes(self.initial)
        self.proposed = self.initial
        with self.assertRaises(ValueError):
            self.promote()

    def test_cannot_rollback_over_user_edit(self):
        self.promote()
        self.source.write_bytes(b"other")
        with self.assertRaises(ValueError):
            a.revert(self.root, self.record, p.get, p.put)
        self.assertEqual(self.source.read_bytes(), b"other")

    def test_holdout_and_protected_paths(self):
        for path in ["tools/autoapply.py", "tests/test_apply.py", "projects/other.py"]:
            with self.assertRaises(ValueError):
                a.read_target(self.root, dict(self.spec, path=path))
        with self.assertRaises(ValueError):
            a.cases(dict(self.spec, holdout=self.spec["examples"]))

    def test_contract_files(self):
        for spec in json.loads((ROOT / "tools/contracts.json").read_text(encoding="utf-8")):
            _, raw = a.read_target(ROOT, spec)
            self.assertTrue(all(a.score(raw, spec)), spec["function"])

    def test_user_batch_then_noop_and_rollback(self):
        folder = self.root / "tools/transforms"
        folder.mkdir()
        file = folder / "label.py"
        file.write_bytes(self.initial)
        p.put(self.root / "tools/contracts.json", [])
        base = self.root / "local/pipeline"
        spec = dict(self.spec, path="tools/transforms/label.py")
        p.put(base / "contracts.json", {"tasks": [spec]})
        with patch.multiple(p, ROOT=self.root, BASE=base, STATUS=base / "status.json",
                            CONTROL=base / "stop", JOB=base / "job.json"):
            with patch.object(p.Supervisor, "group", side_effect=[["' '.join(s.split())", "s"], ["YES"]]) as group:
                self.assertEqual(p.develop(True), 0)
                self.assertEqual(p.develop(True), 0)
                self.assertEqual(group.call_count, 2)
            self.assertEqual(file.read_bytes(), self.proposed)
            title, diff = console_panel.preview_patch(p, p.get(p.STATUS))
            self.assertEqual(title, "Применено")
            self.assertIn("split()", diff)
            p.rollback()
            self.assertEqual(file.read_bytes(), self.initial)
