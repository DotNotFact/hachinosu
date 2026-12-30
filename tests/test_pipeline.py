"""Offline contracts for the local controller and the patch boundary."""
import io
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import time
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

    def install_skill(self, name):
        source = ROOT / "skills" / name / "SKILL.md"
        target = p.ROOT / "skills" / name / "SKILL.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        text = source.read_text(encoding="utf-8")
        target.write_text(text, encoding="utf-8")
        return text

    def test_malformed_and_generic_terms(self):
        for separator in ("—", "−", "‑", "–"):
            self.assertEqual(routing.norm("PROOF" + separator + "OF" + separator + "WORK"), "proof-of-work")
        for phrases in [["работу"], ["new command"], ["foo"], [1], []]:
            with self.assertRaises(ValueError):
                routing.validate(phrases, ["работу"])

    def test_consult_injects_only_relevant_skill(self):
        skill = p.ROOT / "skills" / "review" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        marker = "Review procedure marker\n" + "Review context. " * 150
        self.assertGreater(len(marker.encode()), 2048)
        skill.write_text(marker, encoding="utf-8")
        prompts = []

        def answer(conn, prompt, max_tokens=None):
            prompts.append(prompt)
            return "ok", (3, 2)

        supervisor = p.Supervisor(1, "review", "tmp")
        with patch.object(p, "request", answer):
            supervisor.consult("Сделай ревью исправления очереди", "key")
        self.assertEqual(len(prompts), 12)
        self.assertEqual(supervisor.files_loaded, {"skills/review/SKILL.md"})
        self.assertTrue(all("Review procedure marker" in prompt for prompt in prompts[:10]))
        self.assertFalse(any("Relevant Hachinosu skill" in prompt for prompt in prompts[10:]))
        self.assertEqual(p.skill_context.load_skill(p.ROOT, "Создай проект my-store"), ("", []))

    def test_consult_with_real_skills_passes_all_routes(self):
        routes = json.loads((ROOT / "tools/routing.json").read_text(encoding="utf-8"))
        self.assertEqual(set(routes), {"review", "handoff", "claims-check", "proof-of-work", "grill-me"})
        for name, cases in routes.items():
            with self.subTest(route=name):
                text = self.install_skill(name)
                prompts = []

                def answer(conn, prompt, max_tokens=None):
                    prompts.append(prompt)
                    return "ok", (3, 2)

                supervisor = p.Supervisor(1, name, "tmp-" + name)
                with patch.object(p, "request", answer):
                    supervisor.consult(cases[0][0], "key-" + name)
                self.assertEqual(len(prompts), 12)
                self.assertEqual(supervisor.files_loaded, {f"skills/{name}/SKILL.md"})
                self.assertTrue(all(text in prompt for prompt in prompts[:10]))
                self.assertFalse(any("Relevant Hachinosu skill" in prompt for prompt in prompts[10:]))
                self.assertEqual(supervisor.data["state"], "draft")

    def test_consult_budget_margin_real_skills(self):
        # канарейка: запас бюджета consult на каждом маршруте должен оставаться
        # заметным, иначе рост SKILL.md упрётся в "round budget" в бою
        routes = json.loads((ROOT / "tools/routing.json").read_text(encoding="utf-8"))
        for name, cases in routes.items():
            with self.subTest(route=name):
                self.install_skill(name)
                prompts = []

                def answer(conn, prompt, max_tokens=None):
                    prompts.append(prompt)
                    return "ok", (3, 2)

                supervisor = p.Supervisor(1, name, "tmp-" + name)
                with patch.object(p, "request", answer):
                    supervisor.consult(cases[0][0], "key-" + name)
                panel = prompts[:10]
                self.assertEqual(len(panel), 10)
                reserved = sum(p.reserved_bytes(item, p.CONSULT_MAX_TOKENS)
                               for item in panel)
                margin = p.BUDGET_CONSULT - reserved
                self.assertGreaterEqual(
                    margin, 4096,
                    f"маршрут {name}: запас consult-бюджета {margin} байт "
                    f"(reserved {reserved} из {p.BUDGET_CONSULT}); ужми "
                    f"skills/{name}/SKILL.md или обоснуй рост BUDGET_CONSULT")

    def test_development_draft_injects_relevant_skill(self):
        text = self.install_skill("review")
        p.enqueue("tools/example.py", "1", "1", "Сделай ревью исправления очереди")
        prompts = []

        def answer(conn, prompt, max_tokens=None):
            prompts.append(prompt)
            return ("answer = 1", (5, 5)) if "replacement Python code" in prompt else ("YES", (5, 5))

        with patch.object(p, "request", answer):
            self.assertEqual(p.run(1, quiet=True), 0)
        self.assertTrue(any(text in prompt for prompt in prompts))
        self.assertEqual(p.get(p.STATUS)["state"], "draft")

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
        # под нагрузкой Windows отклоняет rename/open (AV/индексатор в scratch\tmp);
        # ретрай put() в 200ms не покрывает окно -> stop() в worker-потоке падал
        # PermissionError -> state "blocked" вместо "stopped". Делаем I-O теста
        # отказоустойчивым, не трогая проверяемое поведение.
        real_replace, real_mkdir, real_open = os.replace, os.mkdir, io.open

        def retry(call, *args, **kwargs):
            for _ in range(500):
                try:
                    return call(*args, **kwargs)
                except PermissionError:
                    time.sleep(0.001)
            return call(*args, **kwargs)

        calls = {"n": 0}

        def stop_now(*args):
            calls["n"] += 1
            if calls["n"] == 1:
                p.stop()  # детерминированный триггер: счётчик
            return ('["ревью"]', (5, 5))

        traces = p.ROOT / "state" / "traces"
        before = set(traces.glob("*.jsonl")) if traces.exists() else set()
        with patch.object(p, "request", stop_now), \
                patch.object(os, "replace", lambda s, d, *a, **k: retry(real_replace, s, d, *a, **k)), \
                patch.object(os, "mkdir", lambda *a, **k: retry(real_mkdir, *a, **k)), \
                patch.object(io, "open", lambda f, m="r", *a, **k: retry(real_open, f, m, *a, **k)):
            self.assertEqual(p.run(3, quiet=True), 1)
        status = p.get(p.STATUS)
        self.assertEqual(status["state"], "stopped", status)
        self.assertFalse(p.ROUTES.exists())
        new = [f for f in traces.glob("*.jsonl") if f not in before]  # только новые
        self.assertEqual(len(new), 1, sorted(new))
        self.assertGreaterEqual(json.loads(new[0].read_text(encoding="utf-8"))["elapsed_ms"], 0)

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
            self.assertIn("cache ?", panel)
            self.assertIn("usd ?", panel)
            self.assertIn("[S]", panel)
            self.assertLess(max(map(len, panel.splitlines())), width)
        known = console_panel.render(dict(state="idle", tokens_in=10, tokens_out=5,
                                           cache_read_tokens=100, cache_write_tokens=20,
                                           usd=0.0), [], 76)
        self.assertIn("Токены 15", known)
        self.assertIn("cache 100/20", known)
        self.assertIn("usd 0", known)
        partial = console_panel.render(dict(state="idle", tokens_in=1, tokens_out=1), [], 76)
        self.assertIn("cache ?", partial)
        self.assertIn("usd ?", partial)
