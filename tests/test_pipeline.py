"""Offline contracts for the local controller and the patch boundary."""
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import console_panel
import pipeline as p
import development
import routing
sys.path.pop(0)


class ManifestTests(unittest.TestCase):
    def test_cli_catalog_has_boundaries_and_no_unregistered_entries(self):
        import subprocess
        command = [sys.executable, "-B", "-X", "utf8", ROOT / "tools/skills-check.py"]
        result = subprocess.run([*command, "--strict"], capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout)
        detail = subprocess.run([*command, "--describe", "review"], capture_output=True,
                                encoding="utf-8", timeout=10)
        self.assertIn("Не использовать", detail.stdout)
        self.assertEqual(detail.returncode, 0)
        unknown = subprocess.run([*command, "--describe", "../other"], capture_output=True, timeout=10)
        self.assertEqual(unknown.returncode, 2)

    def test_list_and_invalid_mapping(self):
        parse = runpy.run_path(str(ROOT / "tools/skills-check.py"))["parse_front"]
        self.assertEqual(parse("---\nresources:\n  - scripts\n  - assets\n---")["resources"],
                         ["scripts", "assets"])
        for sample in ["name: one\nname: two", " : x", "resources: scalar\n  - unexpected"]:
            self.assertIsNone(parse("---\n" + sample + "\n---"), sample)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        base = root / "local/pipeline"
        swap = patch.multiple(p, ROOT=root, BASE=base, STATUS=base / "status.json",
                              CONTROL=base / "stop", ROUTES=base / "routes.json", JOB=base / "job.json")
        swap.start()
        self.addCleanup(swap.stop)
        self.file = root / "tools/example.py"
        self.file.parent.mkdir()
        self.file.write_text("answer = 0\n", encoding="utf-8")

    def test_malformed_and_generic_terms(self):
        for separator in ("—", "−", "‑", "–"):
            self.assertEqual(routing.norm("PROOF" + separator + "OF" + separator + "WORK"), "proof-of-work")
        for phrases in [["работу"], ["new command"], ["foo"], [1], []]:
            with self.assertRaises(ValueError):
                routing.validate(phrases, ["работу"])

    def test_swarm_read_only_and_group_reviews(self):
        requests = []

        def answer(conn, prompt, limit):
            requests.append(prompt)
            return "summary" if "untrusted data" in prompt else "test", (18, 8)

        with patch.object(p, "request", answer):
            self.assertEqual(p.swarm("private topic", quiet=True), 0)
        status = p.get(p.STATUS)
        self.assertEqual(status["callbacks"], 12)
        self.assertEqual(sum("untrusted data" in r for r in requests), 2)
        self.assertIn("summary", console_panel.preview_patch(p, status)[1])
        self.assertEqual(console_panel.render(status, [status], 90).count("СОВЕТ ЗАВЕРШЁН"), 2)
        self.assertNotIn("private topic", json.dumps(status))
        self.assertEqual(self.file.read_text(), "answer = 0\n")
        with self.assertRaises(ValueError):
            p.swarm("  ")

    def test_swarm_unusable_response_fails_closed(self):
        with patch.object(p, "request", return_value=("", (2, 0))):
            self.assertEqual(p.swarm("test", quiet=True), 1)
        self.assertEqual(p.get(p.STATUS)["state"], "blocked")
        self.assertFalse((p.BASE / "advice").exists())

    def test_worker_callbacks_revision_and_rollback(self):
        def answer(conn, prompt):
            return ('YES' if "Независимо" in prompt else '["ревью"]', (10, 5))
        with patch.object(p, "request", answer):
            self.assertEqual(p.run(1, quiet=True), 0)
        data = p.get(p.STATUS)
        self.assertEqual((data["callbacks"], data["reserved"], data["tokens_in"]), (3, 0, 30))
        self.assertTrue(routing.matches("review", "нужно ревью", p.routes()["review"]))
        p.rollback()
        self.assertEqual(p.routes(), {})
        with self.assertRaises(ValueError):
            p.rollback()

    def test_stop_between_rounds_preserves_rollback(self):
        requests = []
        def answer(conn, prompt):
            requests.append(prompt)
            return ('YES' if "Независимо" in prompt else '["ревью"]', (10, 5))
        original = p.Supervisor.run
        stops = []
        def boundary(supervisor, *args):
            result = original(supervisor, *args)
            stops.append(p.stop())
            return result
        with patch.object(p, "request", answer), patch.object(p.Supervisor, "run", boundary):
            p.run(2, quiet=True)
        self.assertEqual(stops, ["stopping"])
        self.assertEqual(len(requests), 3)
        self.assertEqual(p.stop(), "accepted")
        p.rollback()
        self.assertEqual(p.routes(), {})

    def test_invalid_run_arguments_cannot_start_model(self):
        with patch.object(p, "run") as worker:
            for args in (["run", "1", "extra"], ["auto", "2"], ["develop", "preview"]):
                with self.assertRaises(ValueError):
                    p.main(args)
            worker.assert_not_called()

    def test_idle_controller_stops_without_another_request(self):
        def answer(conn, prompt):
            return ('YES' if "Независимо" in prompt else '["ревью"]', (10, 5))
        def idle(_):
            self.assertEqual(p.get(p.STATUS)["state"], "waiting")
            self.assertEqual(p.stop(), "stopping")
        with patch.object(p, "request", answer), patch.object(p.time, "sleep", idle):
            self.assertEqual(p.run(1, continuous=True, quiet=True), 0)
        self.assertEqual(p.get(p.STATUS)["state"], "stopped")
        self.assertEqual(p.get(p.BASE / "batch.json"), {})
        p.rollback()
        self.assertEqual(p.routes(), {})

    def test_duplicate_accounting_is_rejected(self):
        supervisor = p.Supervisor(1, "review", "tmp")
        supervisor.pending["call"] = 20
        supervisor.accept("call", ("ok", (8, 2)))
        with self.assertRaises(ValueError):
            supervisor.accept("call", ("ok", (8, 2)))
        self.assertEqual(supervisor.data["tokens_in"], 8)

    def test_no_apply_on_stop_or_unknown(self):
        def stop_now(*args):
            p.stop()
            return ('["ревью"]', (5, 5))
        with patch.object(p, "request", stop_now):
            self.assertEqual(p.run(3, quiet=True), 1)
        self.assertEqual(p.get(p.STATUS)["state"], "stopped", p.get(p.STATUS))
        self.assertFalse(p.ROUTES.exists())
        self.assertEqual(len(list((p.ROOT / "state/traces").glob("*.jsonl"))), 1)
        trace = next((p.ROOT / "state/traces").glob("*.jsonl"))
        self.assertGreaterEqual(json.loads(trace.read_text(encoding="utf-8"))["elapsed_ms"], 0)

    def test_denial_and_wrong_review_block(self):
        for decision, state in [("NO", "rejected"), ("?", "blocked")]:
            with patch.object(p.Supervisor, "group", side_effect=[['["ревью"]'], [decision]]):
                out = p.Supervisor(1, "review", state).run()
                self.assertEqual(out["state"], state)
                self.assertFalse(p.ROUTES.exists())

    def test_patch_draft_never_writes_or_executes(self):
        p.enqueue("tools/example.py", "1", "1", "Fix the result")
        with patch.object(p.Supervisor, "group", side_effect=[["bad syntax !", "answer = 42"], ["YES"]]):
            self.assertEqual(p.run(1, quiet=True), 0)
        self.assertEqual(self.file.read_text(), "answer = 0\n")
        draft = p.get(next((p.BASE / "drafts").glob("*.json")))
        self.assertIn("+answer = 42", draft["patch"])
        self.assertFalse(draft["executed"])
        self.assertFalse(p.get(p.JOB))

    def test_boundary_and_concurrent_changes(self):
        for path in ["../tools/example.py", "tools/../example.py", "projects/foreign.py"]:
            with self.assertRaises(ValueError):
                p.enqueue(path, "1", "1", "change")
        p.enqueue("tools/example.py", "1", "1", "change")
        self.file.write_text("answer = 2\n")
        with self.assertRaises(ValueError):
            development.target(p.ROOT, p.get(p.JOB))

    def test_interrupted_state_is_archived(self):
        p.put(p.STATUS, dict(session="stale", state="running", reserved=150))
        with self.assertRaises(ValueError):
            p.run(1)
        p.recover()
        self.assertEqual(p.get(p.STATUS)["state"], "stopped")
        self.assertEqual(p.get(p.STATUS)["reserved"], 150)

    def test_panel_width_and_unknown_usage(self):
        for width in [38, 76, 128]:
            panel = console_panel.render(dict(state="stopped", reserved=10), [], width)
            self.assertIn("Токены ?", panel)
            self.assertIn("[S]", panel)
            self.assertLess(max(map(len, panel.splitlines())), width)
