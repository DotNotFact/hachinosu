import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
try:
    import rounds
finally:
    sys.path.pop(0)


class RoundsTest(unittest.TestCase):
    def test_bad_receipt_is_not_success(self):
        for raw in ("[]", "null", "42", "not-json"):
            with mock.patch.object(subprocess, "run", return_value=mock.Mock(stdout=raw)):
                self.assertFalse(rounds.wait_for("one", 10))

    def test_linked_detects_reparse_and_real_junction(self):
        import os
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            target = root / "target"
            target.mkdir()
            plain = target / "file.txt"
            plain.write_text("x", encoding="utf-8")
            self.assertFalse(rounds._linked(plain))
            with mock.patch.object(rounds.os, "lstat",
                                   return_value=SimpleNamespace(st_mode=0, st_file_attributes=0x400)):
                self.assertTrue(rounds._linked(plain))
            if os.name == "nt":
                junction = root / "link"
                made = subprocess.run(
                    ["cmd", "/d", "/s", "/c", "mklink", "/J", str(junction), str(target)],  # approval-scan: allow cmd-shell - NTFS junction fixture
                    capture_output=True, text=True, encoding="utf-8", errors="replace")
                self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
                try:
                    self.assertTrue(rounds._linked(junction / "file.txt"))
                finally:
                    junction.rmdir()
                self.assertTrue(plain.exists())

    def test_missing_usage_is_not_zero(self):
        row = dict(gate="ok", outcome="done", tokens_in=0, tokens_out=0, usage_known=False)
        self.assertEqual(dict(rounds.metrics([row]))["Измерено токенов"], "—")
        known = dict(row, usage_known=True, elapsed_ms=1200)
        stats = dict(rounds.metrics([row, known]))
        self.assertEqual(stats["Измерено токенов"], 0)
        self.assertEqual(stats["Известен расход"], "1/2")
        self.assertEqual(stats["Медиана времени, мс"], 1200)

    def test_invalid_optional_metrics(self):
        row = dict(task="x", session="s", round=1, ts="2026-01-01", model="m",
                   tokens_in=1, tokens_out=3, gate="ok", outcome="done")
        path = self.root / "sample.jsonl"
        for bad in (dict(usage_known="false"), dict(elapsed_ms=-1), dict(elapsed_ms=True)):
            path.write_text(json.dumps({**row, **bad}))
            self.assertTrue(rounds.check_file(path))

    def setUp(self):
        self.job = {"task": "demo", "requests": ["one", "two"], "seconds": 20}
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        env = mock.patch.multiple(rounds, ROOT=self.root, STATE=self.root, TRACE=self.root / "traces")
        env.start()
        self.addCleanup(env.stop)

    def test_strict_comparison(self):
        inputs = {"held_in": {"baseline": {"a": False}, "candidate": {"a": True}},
                  "held_out": {"baseline": {"b": True}, "candidate": {"b": True}}}
        self.assertTrue(rounds.compare(inputs))
        inputs["held_out"]["candidate"]["b"] = False
        self.assertFalse(rounds.compare(inputs))
        inputs["held_out"]["candidate"] = {}
        with self.assertRaises(ValueError):
            rounds.compare(inputs)

    def test_rejects_bad_jobs(self):
        for bad in ({"requests": []}, {"requests": ["a", "a"]}, {"seconds": 900},
                    {"owner_returns": True}, {"requests": ["--help"]}):
            with self.assertRaises(ValueError):
                rounds.validate({**self.job, **bad})

    def test_wait_requires_a_successful_matching_receipt(self):
        msg = dict(requestId="one", status="done", outcome="success", turn="own")
        for diff in ({}, {"turn": None}, {"requestId": "foreign"}, {"turn": "shared"},
                     {"status": "unproven"}, {"outcome": "failure"}, {"turn": "unknown"}):
            raw = json.dumps({"ok": True, "result": {**msg, **diff}})
            with mock.patch.object(subprocess, "run", return_value=mock.Mock(stdout=raw)):
                self.assertEqual(rounds.wait_for("one", 45), not diff)

    def test_round_requires_local_gate_and_cannot_replay(self):
        with mock.patch.object(rounds, "enabled", return_value=True), \
                mock.patch.object(rounds, "wait_for", return_value=True), \
                mock.patch.object(subprocess, "run", return_value=mock.Mock(returncode=1)) as verify:
            self.assertFalse(rounds.run_round(self.job))
            verify.assert_called_once()
            with self.assertRaises(ValueError):
                rounds.run_round({**self.job, "requests": ["two", "one"]})
        trace = next(rounds.TRACE.glob("*.jsonl"))
        self.assertFalse(rounds.check_file(trace))
        self.assertEqual(json.loads(trace.read_text())["gate"], "fail")

    def test_stop_after_wait_prevents_verification(self):
        with mock.patch.object(rounds, "enabled", side_effect=[True, False]), \
                mock.patch.object(rounds, "wait_for", return_value=True), \
                mock.patch.object(subprocess, "run") as verify:
            self.assertFalse(rounds.run_round(self.job))
            verify.assert_not_called()

    def test_timeout_traced(self):
        with mock.patch.object(rounds, "enabled", return_value=True), \
                mock.patch.object(rounds, "wait_for", side_effect=subprocess.TimeoutExpired("orca", 5)):
            self.assertFalse(rounds.run_round(self.job))
        record = json.loads(next(rounds.TRACE.glob("*.jsonl")).read_text())
        self.assertEqual(record["outcome"], "budget")

    def test_metrics_and_dashboard_privacy(self):
        row = dict(task="private-test", session="test", round=1, ts="2026-01-01", model="secret-model",
                   tokens_in=1, tokens_out=3, gate="ok", outcome="done",
                   skills_expected=["abc"], skills_loaded=["abc", "xyz"], spec_answers=5)
        self.assertIn("1/2", dict(rounds.metrics([row])).values())
        rounds.TRACE.mkdir()
        cancelled = dict(row, state="stopped", reason="cancelled", gate="skip", outcome="blocked")
        cancelled.pop("skills_expected")
        cancelled.pop("skills_loaded")
        interrupted = dict(cancelled, reason="interrupted")
        stats = dict(rounds.metrics([row, cancelled, interrupted]))
        self.assertEqual(stats["Блокировки"], 1)
        self.assertEqual(stats["Остановлено по запросу"], 1)
        (rounds.TRACE / "test.jsonl").write_text(json.dumps(row) + "\n" + json.dumps(cancelled))
        rounds.dashboard()
        doc = (self.root / "local/dashboard.html").read_text(encoding="utf-8")
        self.assertNotIn("private-test", doc)
        self.assertNotIn("secret-model", doc)
        self.assertIn("<td>Остановлено</td>", doc)
        self.assertIn("1/2", doc)
