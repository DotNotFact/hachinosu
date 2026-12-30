import hashlib
import importlib.util
import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "tools" / "eval-run.py"
spec = importlib.util.spec_from_file_location("eval_run", TOOL)
eval_run = importlib.util.module_from_spec(spec)
spec.loader.exec_module(eval_run)

SAMPLE = """# Evals: demo

### Кейс 1: явный вызов
**prompt:** «Сделай X.»
**expected:**
- [ ] Пункт A
- [ ] Пункт B
**fail-признаки:**
- Сделал Y

### Кейс 2: негативный контроль
**prompt:** «Простой вопрос.»
**expected:**
- [ ] Не разворачивает процедуру

## Приёмка: не хуже и строго лучше
1. шаг
"""


class EvalRunTest(unittest.TestCase):
    def test_run_identity(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.assertEqual(eval_run.run_identity(root), {})
            (root / "VERSION").write_text("1.2.3\n")
            with mock.patch.object(eval_run.harness_tag, "git") as git:
                git.return_value = mock.Mock(returncode=0, stdout="b"*40 + "\n")
                self.assertEqual(eval_run.run_identity(root), {"harness_version": "1.2.3"})
                git.assert_not_called()
                (root / ".git").touch()  # linked worktree
                self.assertEqual(eval_run.run_identity(root)["commit"], "b"*40)
                git.side_effect = FileNotFoundError()
                self.assertEqual(eval_run.run_identity(root), {"harness_version": "1.2.3"})

    def test_digest_binds_case_timeout_and_actual_skill_bytes(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            path = root / "SKILL.md"
            path.write_bytes(b"first")
            def digest(case=1, timeout=30):
                return eval_run.input_digest(root, {"n": case}, timeout)
            first = digest()
            self.assertEqual(first, digest())
            self.assertNotEqual(first, digest(case=2))
            self.assertNotEqual(first, digest(timeout=31))
            path.write_bytes(b"second")
            self.assertNotEqual(first, digest())

    def test_linked_detects_reparse_and_real_junction(self):
        import os
        import subprocess
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            target = root / "target"
            target.mkdir()
            plain = target / "file.txt"
            plain.write_text("x", encoding="utf-8")
            self.assertFalse(eval_run._linked(plain))
            with mock.patch.object(eval_run.os, "lstat",
                                   return_value=SimpleNamespace(st_mode=0, st_file_attributes=0x400)):
                self.assertTrue(eval_run._linked(plain))
            if os.name == "nt":
                junction = root / "link"
                made = subprocess.run(
                    ["cmd", "/d", "/s", "/c", "mklink", "/J", str(junction), str(target)],  # approval-scan: allow cmd-shell - NTFS junction fixture
                    capture_output=True, text=True, encoding="utf-8", errors="replace")
                self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
                try:
                    self.assertTrue(eval_run._linked(junction / "file.txt"))
                    self.assertTrue(eval_run.plain_file(plain))
                    self.assertFalse(eval_run.plain_file(junction / "file.txt"))
                finally:
                    junction.rmdir()
                self.assertTrue(plain.exists())

    def test_judge_requires_reason_on_fail_and_min_passes(self):
        expected = ["a", "b"]
        base = {"items": [{"item": "a", "pass": False}, {"item": "b", "pass": True}], "verdict": "fail"}
        self.assertFalse(eval_run.valid_judge(base, expected))
        self.assertTrue(eval_run.valid_judge({**base, "reason": "a failed"}, expected))
        self.assertFalse(eval_run.valid_judge({**base, "reason": "x" * 501}, expected))
        self.assertTrue(eval_run.valid_judge({
            "items": [{"item": "a", "pass": True}, {"item": "b", "pass": True}], "verdict": "pass"}, expected))
        self.assertFalse(eval_run.valid_judge({
            "items": [{"item": "a", "pass": False}, {"item": "b", "pass": True}], "verdict": "pass"}, expected))
        self.assertIn("reason", eval_run.judge_prompt({"expected": expected, "fail": []}, "answer"))
        cases = [{"n": 1}, {"n": 2}]
        self.assertEqual(eval_run.accepted_case_count(cases, {1: 2, 2: 1}, 0, 2), 1)
        self.assertEqual(eval_run.accepted_case_count(cases, {1: 2, 2: 1}, 2, 3), 1)
        self.assertEqual(eval_run.accepted_case_count(cases, {1: 3, 2: 3}, 3, 3), 2)
        with mock.patch("builtins.print"):
            self.assertEqual(eval_run.main(["eval-run.py", "review", "--repeat", "1", "--min-passes", "2"]), 2)

    def test_usage_requires_real_event(self):
        measure = eval_run.measured_usage
        self.assertIsNone(measure('{"input_tokens":500,"output_tokens":10}'))
        self.assertIsNone(measure('{"usage":{"input_tokens":true,"output_tokens":2}}'))
        self.assertEqual(measure('{"usage":{"prompt_tokens":0,"completion_tokens":0}}'), (0, 0))
        step = '{"type":"step_finish","part":{"id":"a","tokens":{"input":7,"output":2}}}'
        self.assertEqual(measure("\n".join([step, step, step.replace('"a"', '"b"')])), (14, 4))
        self.assertIsNone(measure(step+'\n{"type":"step_finish"}'))

    def test_cache_counters_are_extracted_only_when_present(self):
        self.assertIsNone(eval_run.measured_cache('{"usage":{"input_tokens":5,"output_tokens":2}}'))
        step = '{"type":"step_finish","part":{"id":"a","tokens":{"input":7,"output":2,"cache":{"read":100,"write":10}}}}'
        self.assertEqual(eval_run.measured_cache(step + "\n" + step.replace('"a"', '"b"')), (200, 20))
        summary = '{"usage":{"prompt_tokens":5,"completion_tokens":2,"prompt_tokens_details":{"cached_tokens":40}}}'
        self.assertEqual(eval_run.measured_cache(summary), (40, 0))

    def test_no_model_no_dispatch(self):
        with mock.patch.object(eval_run, "run_opencode") as runner, mock.patch("builtins.print"):
            self.assertEqual(eval_run.main(["run", "handoff", "--run"]), 2)
            runner.assert_not_called()

    def test_working_sets_and_judge_are_separate(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            skill = root / "skills" / "demo"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("guide", encoding="utf-8")
            (skill / "evals.md").write_text(SAMPLE, encoding="utf-8")
            (skill / "private.md").touch()
            seen = set()

            def fake(prompt, model, cwd, timeout):
                work = Path(cwd)
                self.assertNotIn(work, seen)
                seen.add(work)
                files = {f.name for f in work.rglob("*") if f.is_file()}
                if model == "judge":
                    self.assertFalse(files)
                    return '{"verdict":"pass"}', "", 0, 1, True
                self.assertEqual(files, {"SKILL.md"})
                return "answer", "", 0, 1, False

            with mock.patch.multiple(eval_run, ROOT=root, SKILLS=root / "skills",
                                     RESULTS=root / "results", TRACES=root / "traces",
                                     STATS=root / "stats.md", run_opencode=fake), mock.patch("builtins.print"):
                status = eval_run.main(["run", "demo", "--run", "--model", "agent",
                                        "--judge", "judge", "--repeat", "2", "--max-cases", "1"])
            self.assertEqual(status, 1)
            self.assertEqual(len(seen), 4)
            records = list((root / "results").glob("*/*.json"))
            self.assertEqual(len(records), 2)
            self.assertIsNone(json.loads(records[0].read_text(encoding="utf-8"))["rubric"])
            self.assertNotIn("skills_loaded", next((root / "traces").glob("*.jsonl")).read_text())
            traces = next((root / "traces").glob("*.jsonl")).read_text().splitlines()
            self.assertEqual([(json.loads(t)["gate"], json.loads(t)["outcome"]) for t in traces],
                             [("fail", "blocked")] * 2)

    def test_exit_zero_is_not_a_valid_answer(self):
        error = '{"type":"error","error":"unavailable"}'
        partial = '{"part":{"type":"text","text":"partial"}}\n' + error
        for value in ("", "  ", error, partial):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                skill = root / "skills" / "demo"
                skill.mkdir(parents=True)
                (skill / "SKILL.md").write_text("guide", encoding="utf-8")
                (skill / "evals.md").write_text(SAMPLE, encoding="utf-8")
                fake = mock.Mock(return_value=(value, "", 0, 1, False))
                with mock.patch.multiple(eval_run, ROOT=root, SKILLS=root / "skills",
                                         RESULTS=root / "results", TRACES=root / "traces",
                                         STATS=root / "stats.md", run_opencode=fake), mock.patch("builtins.print"):
                    status = eval_run.main(["run", "demo", "--run", "--model", "agent", "--max-cases", "1"])
                self.assertEqual(status, 1)
                trace = json.loads(next((root / "traces").glob("*.jsonl")).read_text())
                self.assertEqual((trace["gate"], trace["outcome"]), ("fail", "blocked"))

    def test_parse_cases(self):
        cases = eval_run.parse_cases(SAMPLE)
        self.assertEqual([c["n"] for c in cases], [1, 2])
        self.assertEqual(cases[0]["prompt"], "«Сделай X.»")
        self.assertEqual(cases[0]["expected"], ["Пункт A", "Пункт B"])
        self.assertEqual(cases[0]["fail"], ["Сделал Y"])
        self.assertEqual(cases[1]["expected"], ["Не разворачивает процедуру"])

    def test_parse_cases_ignores_acceptance_section(self):
        cases = eval_run.parse_cases(SAMPLE)
        self.assertFalse(any("шаг" in c["prompt"] for c in cases))

    def test_trace_record_matches_schema(self):
        rec = eval_run.trace_record("handoff", {"n": 3}, "opencode/x", 10, 2, "ok", "done")
        for key in ("ts", "session", "task", "round", "model", "tokens_in", "tokens_out", "gate", "outcome"):
            self.assertIn(key, rec)
        self.assertEqual(rec["task"], "handoff#3")
        self.assertEqual(rec["gate"], "ok")

    def test_parse_judge_last_valid_json(self):
        raw = 'шум {"verdict":"fail"} ещё {"items":[{"item":"A","pass":true}],"verdict":"pass"}'
        judge = eval_run.parse_judge(raw)
        self.assertEqual(judge["verdict"], "pass")

    def test_extract_text_from_events(self):
        raw = (
            '{"type":"step_start","part":{"type":"step-start"}}\n'
            '{"type":"text","part":{"type":"text","text":"{\\"verdict\\":\\"pass\\"}"}}\n'
        )
        self.assertEqual(eval_run.extract_text(raw), '{"verdict":"pass"}')
        self.assertEqual(eval_run.parse_judge(eval_run.extract_text(raw))["verdict"], "pass")

    def test_parse_judge_missing(self):
        self.assertIsNone(eval_run.parse_judge("нет json"))

    def test_stats_row_has_canonical_columns(self):
        row = eval_run.stats_row(
            "handoff", {"n": 2}, "opencode/x", "r1", True, 10, 5, 12.0,
            "evals/coding-agent/results/2026-12-17/a.json", {"verdict": "pass"},
        )
        self.assertEqual(row.count("|"), 12)
        self.assertIn("handoff#2", row)
        self.assertIn("rubric pass", row)

    def test_render_plan(self):
        plan = eval_run.render_plan("demo", eval_run.parse_cases(SAMPLE), "opencode/x", None, False, 300)
        self.assertIn("кейсов: 2", plan)
        self.assertIn("dry-run", plan)

    def test_cost_and_usd_are_honest_about_unknown(self):
        step_zero = '{"type":"step_finish","part":{"id":"a","tokens":{"input":7,"output":2},"cost":0}}'
        step_paid = '{"type":"step_finish","part":{"id":"b","tokens":{"input":7,"output":2},"cost":0.25}}'
        self.assertEqual(eval_run.measured_cost(step_zero), 0)
        self.assertEqual(eval_run.measured_cost(step_zero + "\n" + step_paid), 0.25)
        self.assertIsNone(eval_run.measured_cost(
            '{"type":"step_finish","part":{"id":"a","tokens":{"input":7,"output":2}}}'))
        self.assertIsNone(eval_run.measured_cost('{"usage":{"input_tokens":5,"output_tokens":2}}'))
        self.assertEqual(eval_run.measured_cost(
            '{"usage":{"input_tokens":5,"output_tokens":2,"cost":0.01}}'), 0.01)
        self.assertIsNone(eval_run.measured_cost(
            step_paid + '\n{"type":"step_finish","part":{"id":"c","tokens":{"input":1,"output":1}}}'))

    def test_usd_zero_only_for_confirmed_free_model(self):
        self.assertEqual(eval_run.measured_usd("", "opencode/demo-free"), 0.0)
        self.assertEqual(eval_run.measured_usd("", "openrouter/demo:free"), 0.0)
        self.assertEqual(eval_run.measured_usd("", "basalt/qwen4-35b-a3b"), 0.0)
        self.assertIsNone(eval_run.measured_usd("", "agent"))
        self.assertIsNone(eval_run.measured_usd("", None))
        self.assertEqual(eval_run.measured_usd(
            '{"usage":{"prompt_tokens":1,"completion_tokens":1,"cost":0.02}}', "agent"), 0.02)
        partial = "\n".join([
            '{"type":"step_finish","part":{"id":"a","tokens":{"input":1,"output":1},"cost":0.01}}',
            '{"type":"step_finish","part":{"id":"b","tokens":{"input":1,"output":1}}}',
        ])
        self.assertIsNone(eval_run.measured_usd(partial, "opencode/demo-free"))
        with tempfile.TemporaryDirectory() as work:
            registry = Path(work) / "registry.json"
            registry.write_text(json.dumps({"openrouter_free": ["vendor/free-model"]}), encoding="utf-8")
            self.assertEqual(eval_run.measured_usd("", "openrouter/vendor/free-model", registry), 0.0)
            self.assertIsNone(eval_run.measured_usd("", "vendor/paid-model", registry))

    def test_cache_hit_ratio_requires_known_input_and_cache(self):
        step = ('{"type":"step_finish","part":{"id":"a","tokens":'
                '{"input":100,"output":5,"cache":{"read":100,"write":0}}}}')
        self.assertEqual(eval_run.measured_cache_ratio(step), 0.5)
        self.assertIsNone(eval_run.measured_cache_ratio(
            '{"type":"step_finish","part":{"id":"a","tokens":{"input":100,"output":5}}}'))
        summary = ('{"usage":{"prompt_tokens":100,"completion_tokens":5,'
                    '"prompt_tokens_details":{"cached_tokens":40}}}')
        self.assertEqual(eval_run.measured_cache_ratio(summary), 0.4)
        self.assertIsNone(eval_run.measured_cache_ratio(
            '{"usage":{"input_tokens":100,"output_tokens":5}}'))
        self.assertIsNone(eval_run.measured_cache_ratio(
            '{"type":"step_finish","part":{"id":"a","tokens":'
            '{"input":0,"output":0,"cache":{"read":0,"write":0}}}}'))

    def test_resource_counter_format(self):
        self.assertEqual(eval_run.format_resources(None, None, None, 123),
                         "tokens=unknown cache=unknown usd=unknown elapsed_ms=123")
        self.assertEqual(eval_run.format_resources((10, 5), (100, 20), 0.0, 1000),
                         "tokens=10/5 cache=100/20 usd=0 elapsed_ms=1000")
        self.assertEqual(eval_run.format_resources((1, 2), (0, 0), 0.001234, 0),
                         "tokens=1/2 cache=0/0 usd=0.001234 elapsed_ms=0")

    def test_run_writes_cache_ratio_usd_and_prints_resources(self):
        events = "\n".join([
            '{"type":"text","part":{"type":"text","text":"answer"}}',
            '{"type":"step_finish","part":{"id":"s1","tokens":'
            '{"input":100,"output":5,"cache":{"read":100,"write":0}}}}',
            '{"type":"step_finish","part":{"id":"s2","tokens":'
            '{"input":100,"output":5,"cache":{"read":100,"write":0}}}}',
        ])
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            skill = root / "skills" / "demo"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("guide", encoding="utf-8")
            (skill / "evals.md").write_text(SAMPLE, encoding="utf-8")
            fake = mock.Mock(return_value=(events, "", 0, 1, False))
            with mock.patch.multiple(eval_run, ROOT=root, SKILLS=root / "skills",
                                      RESULTS=root / "results", TRACES=root / "traces",
                                      STATS=root / "stats.md", run_opencode=fake), \
                    mock.patch("builtins.print") as printed:
                status = eval_run.main(["run", "demo", "--run", "--model",
                                         "opencode/demo-free", "--max-cases", "1"])
            self.assertEqual(status, 0)
            trace = json.loads(next((root / "traces").glob("*.jsonl")).read_text(encoding="utf-8"))
            self.assertEqual(trace["tokens_in"], 200)
            self.assertEqual(trace["tokens_out"], 10)
            self.assertEqual(trace["cache_read_tokens"], 200)
            self.assertEqual(trace["cache_write_tokens"], 0)
            self.assertEqual(trace["cache_hit_ratio"], 0.5)
            self.assertEqual(trace["usd"], 0.0)
            self.assertEqual(trace["elapsed_ms"], 1000)
            record = json.loads(next((root / "results").glob("*/*.json")).read_text(encoding="utf-8"))
            self.assertEqual(record["cache_hit_ratio"], 0.5)
            self.assertEqual(record["usd"], 0.0)
            self.assertEqual(record["elapsed_ms"], 1000)
            output = "\n".join(call.args[0] for call in printed.call_args_list
                                if call.args and isinstance(call.args[0], str))
            self.assertRegex(output, r"tokens=200/10 cache=200/0 usd=0 elapsed_ms=1000")

    def test_unknown_resources_are_not_zero(self):
        events = "\n".join([
            '{"type":"text","part":{"type":"text","text":"answer"}}',
            '{"type":"step_finish","part":{"id":"s1","tokens":{"input":10,"output":2}}}',
        ])
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            skill = root / "skills" / "demo"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("guide", encoding="utf-8")
            (skill / "evals.md").write_text(SAMPLE, encoding="utf-8")
            fake = mock.Mock(return_value=(events, "", 0, 1, False))
            with mock.patch.multiple(eval_run, ROOT=root, SKILLS=root / "skills",
                                      RESULTS=root / "results", TRACES=root / "traces",
                                      STATS=root / "stats.md", run_opencode=fake), \
                    mock.patch("builtins.print") as printed:
                status = eval_run.main(["run", "demo", "--run", "--model",
                                         "agent", "--max-cases", "1"])
            self.assertEqual(status, 0)
            trace = json.loads(next((root / "traces").glob("*.jsonl")).read_text(encoding="utf-8"))
            self.assertNotIn("cache_read_tokens", trace)
            self.assertIsNone(trace["cache_hit_ratio"])
            self.assertIsNone(trace["usd"])
            record = json.loads(next((root / "results").glob("*/*.json")).read_text(encoding="utf-8"))
            self.assertIsNone(record["cache_read_tokens"])
            self.assertIsNone(record["cache_hit_ratio"])
            self.assertIsNone(record["usd"])
            output = "\n".join(call.args[0] for call in printed.call_args_list
                                if call.args and isinstance(call.args[0], str))
            self.assertRegex(output, r"tokens=10/2 cache=unknown usd=unknown elapsed_ms=1000")

    def test_skill_hashes_bind_loaded_skill_file_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "skills"
            (root / "demo").mkdir(parents=True)
            data = b"skill guide bytes"
            (root / "demo" / "SKILL.md").write_bytes(data)
            expected = hashlib.sha256(data).hexdigest()
            loaded = [".agents/skills/demo/SKILL.md", "tools/claims-check.py"]
            hashes, missing = eval_run.skill_hash_report(loaded, skills_root=root)
            self.assertEqual(hashes, {"skills/demo/SKILL.md": expected})
            self.assertEqual(missing, [])
            self.assertEqual(eval_run.skill_hashes(loaded, skills_root=root),
                             {"skills/demo/SKILL.md": expected})
            self.assertEqual(eval_run.skill_hashes(["skills/demo/SKILL.md"], skills_root=root),
                             {"skills/demo/SKILL.md": expected})
            (root / "demo" / "SKILL.md").write_bytes(b"changed")
            self.assertEqual(eval_run.skill_hashes(loaded, skills_root=root),
                             {"skills/demo/SKILL.md": hashlib.sha256(b"changed").hexdigest()})
            empty_root = Path(temp) / "empty-skills"
            empty_root.mkdir()
            hashes, missing = eval_run.skill_hash_report(loaded, skills_root=empty_root)
            self.assertEqual(hashes, {})
            self.assertEqual(missing, ["skills/demo/SKILL.md"])

    def test_trace_record_and_run_end_event_carry_skill_hashes(self):
        hashes = {"skills/handoff/SKILL.md": "a" * 64}
        rec = eval_run.trace_record("handoff", {"n": 1}, "opencode/x", 1, 2, "ok", "done",
                                      skill_hashes=hashes)
        self.assertEqual(rec["skill_hashes"], hashes)
        self.assertNotIn("skill_hashes", eval_run.trace_record(
            "handoff", {"n": 1}, "opencode/x", 1, 2, "ok", "done"))
        trace = {
            "model": "opencode/x", "tokens_in": 1, "tokens_out": 2,
            "usd": None, "elapsed_ms": 250, "gate": "fail", "outcome": "blocked",
        }
        event = eval_run.run_end_event("r1", "handoff", trace, hashes,
                                        error="timeout")
        self.assertEqual(event["event"], "run_end")
        self.assertEqual(event["status"], "error")
        self.assertIsNone(event["usd"])
        self.assertEqual(event["latency_ms"], 250)
        self.assertEqual(event["skill_sha256"], "a" * 64)
        self.assertEqual(event["error"], "timeout")
        self.assertNotIn("cache_read_tokens", event)

    def test_run_writes_skill_hashes_and_optional_event_log(self):
        events = "\n".join([
            '{"type":"text","part":{"type":"text","text":"answer"}}',
            '{"type":"step_finish","part":{"id":"s1","tokens":'
            '{"input":100,"output":5,"cache":{"read":100,"write":0}}}}',
        ])
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            skill = root / "skills" / "demo"
            skill.mkdir(parents=True)
            guide = b"guide bytes v1"
            (skill / "SKILL.md").write_bytes(guide)
            (skill / "evals.md").write_text(SAMPLE, encoding="utf-8")
            event_log_path = root / "state" / "events.jsonl"
            fake = mock.Mock(return_value=(events, "", 0, 1, False))
            with mock.patch.multiple(eval_run, ROOT=root, SKILLS=root / "skills",
                                      RESULTS=root / "results", TRACES=root / "traces",
                                      STATS=root / "stats.md", run_opencode=fake), \
                    mock.patch("builtins.print"):
                status = eval_run.main(["run", "demo", "--run", "--model",
                                         "opencode/demo-free", "--max-cases", "1",
                                         "--event-log", str(event_log_path)])
            self.assertEqual(status, 0)
            expected = hashlib.sha256(guide).hexdigest()
            trace = json.loads(next((root / "traces").glob("*.jsonl")).read_text(encoding="utf-8"))
            self.assertEqual(trace["skill_hashes"], {"skills/demo/SKILL.md": expected})
            self.assertEqual(trace["usd"], 0.0)
            record = json.loads(next((root / "results").glob("*/*.json")).read_text(encoding="utf-8"))
            self.assertEqual(record["skill_hashes"], {"skills/demo/SKILL.md": expected})
            self.assertEqual(record["skill_hash_errors"], [])
            self.assertEqual(record["usd"], 0.0)
            logged = [json.loads(line)
                      for line in event_log_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(logged), 1)
            self.assertEqual(logged[0]["event"], "run_end")
            self.assertEqual(logged[0]["run_id"], record["run_id"])
            self.assertEqual(logged[0]["status"], "ok")
            self.assertEqual(logged[0]["skill"], "demo")
            self.assertEqual(logged[0]["skill_sha256"], expected)
            self.assertEqual(logged[0]["tokens_in"], 100)
            self.assertEqual(logged[0]["tokens_out"], 5)
            self.assertEqual(logged[0]["usd"], 0.0)
            self.assertEqual(logged[0]["latency_ms"], 1000)
            self.assertEqual(logged[0]["cache_read_tokens"], 100)
            self.assertEqual(logged[0]["cache_write_tokens"], 0)

    def test_run_without_event_log_flag_writes_no_event_log(self):
        events = "\n".join([
            '{"type":"text","part":{"type":"text","text":"answer"}}',
            '{"type":"step_finish","part":{"id":"s1","tokens":{"input":10,"output":2}}}',
        ])
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            skill = root / "skills" / "demo"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("guide", encoding="utf-8")
            (skill / "evals.md").write_text(SAMPLE, encoding="utf-8")
            fake = mock.Mock(return_value=(events, "", 0, 1, False))
            with mock.patch.multiple(eval_run, ROOT=root, SKILLS=root / "skills",
                                      RESULTS=root / "results", TRACES=root / "traces",
                                      STATS=root / "stats.md", run_opencode=fake), \
                    mock.patch("builtins.print"):
                status = eval_run.main(["run", "demo", "--run", "--model",
                                         "agent", "--max-cases", "1"])
            self.assertEqual(status, 0)
            self.assertEqual(list(root.rglob("events.jsonl")), [])
            trace = json.loads(next((root / "traces").glob("*.jsonl")).read_text(encoding="utf-8"))
            self.assertEqual(trace["skill_hashes"],
                             {"skills/demo/SKILL.md": hashlib.sha256(b"guide").hexdigest()})
            self.assertIsNone(trace["usd"])

    def test_wilson_interval_values_and_edges(self):
        low, high = eval_run.wilson_interval(8, 10)
        self.assertAlmostEqual(low, 0.4902, places=4)
        self.assertAlmostEqual(high, 0.9433, places=4)
        self.assertEqual(eval_run.wilson_interval(1, 1), (0.206543, 1.0))
        self.assertEqual(eval_run.wilson_interval(0, 1), (0.0, 0.793457))
        self.assertIsNone(eval_run.wilson_interval(0, 0))
        self.assertIsNone(eval_run.wilson_interval(1, 0))
        self.assertIsNone(eval_run.wilson_interval(-1, 5))
        self.assertIsNone(eval_run.wilson_interval(6, 5))
        self.assertIsNone(eval_run.wilson_interval(True, 1))
        self.assertIsNone(eval_run.wilson_interval(1, 1, z=0))
        result = eval_run.wilson_result(8, 10)
        self.assertEqual(result["successes"], 8)
        self.assertEqual(result["trials"], 10)
        self.assertEqual(result["z"], 1.96)
        self.assertAlmostEqual(result["low"], 0.4902, places=4)
        self.assertAlmostEqual(result["high"], 0.9433, places=4)
        self.assertIsNone(eval_run.wilson_result(0, 0))

    def test_wilson_recorded_in_result_trace_and_stdout(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            skill = root / "skills" / "demo"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("guide", encoding="utf-8")
            (skill / "evals.md").write_text(SAMPLE, encoding="utf-8")
            fake = mock.Mock(return_value=("answer", "", 0, 1, False))
            with mock.patch.multiple(eval_run, ROOT=root, SKILLS=root / "skills",
                                      RESULTS=root / "results", TRACES=root / "traces",
                                      STATS=root / "stats.md", run_opencode=fake), \
                    mock.patch("builtins.print") as printed:
                status = eval_run.main(["run", "demo", "--run", "--model", "agent",
                                         "--max-cases", "1", "--repeat", "2"])
            self.assertEqual(status, 0)
            records = [json.loads(path.read_text(encoding="utf-8"))
                       for path in sorted((root / "results").glob("*/*.json"))]
            self.assertEqual(len(records), 2)
            expected = eval_run.wilson_result(2, 2)
            for record in records:
                self.assertIsNotNone(record["wilson_interval"])
                self.assertEqual(record["wilson_interval"]["trials"], 2)
            self.assertEqual(records[-1]["wilson_interval"], expected)
            traces = [json.loads(line) for line in
                       next((root / "traces").glob("*.jsonl")).read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(traces), 2)
            for trace in traces:
                self.assertIn("wilson_interval", trace)
                self.assertEqual(trace["wilson_interval"]["trials"], 2)
            output = "\n".join(call.args[0] for call in printed.call_args_list
                                if call.args and isinstance(call.args[0], str))
            stats_lines = [line for line in output.splitlines() if line.startswith("eval_stats: ")]
            self.assertEqual(len(stats_lines), 1)
            stats = json.loads(stats_lines[0].split("eval_stats: ", 1)[1])
            self.assertEqual(stats["attempts"], 2)
            self.assertEqual(stats["passes"], 2)
            self.assertEqual(stats["accepted"], 1)
            self.assertEqual(stats["wilson_interval"], expected)
            no_wilson = eval_run.trace_record("handoff", {"n": 1}, "opencode/x", 1, 2, "ok", "done")
            self.assertNotIn("wilson_interval", no_wilson)

    def test_holdout_file_excluded_from_tuning_and_used_by_holdout_only(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            skill = root / "skills" / "demo"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("guide", encoding="utf-8")
            (skill / "evals.md").write_text(SAMPLE, encoding="utf-8")
            holdout = root / "evals" / "golden" / "holdout.jsonl"
            holdout.parent.mkdir(parents=True)
            holdout.write_text(
                json.dumps({"id": "demo#1", "prompt": "holdout prompt"}, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(eval_run.read_case_ids(holdout), {"demo#1"})
            plain_ids = root / "ids.txt"
            plain_ids.write_text("demo#2\n", encoding="utf-8")
            self.assertEqual(eval_run.read_case_ids(plain_ids), {"demo#2"})
            cases = eval_run.parse_cases(SAMPLE)
            self.assertEqual([c["n"] for c in eval_run.select_cases(
                cases, "demo", holdout_ids={"demo#1"})], [2])
            self.assertEqual([c["n"] for c in eval_run.select_cases(
                cases, "demo", exclude_ids={"demo#2"})], [1])
            self.assertEqual([c["n"] for c in eval_run.select_cases(
                cases, "demo", holdout_ids={"demo#1"}, holdout_only=True)], [1])
            with self.assertRaises(ValueError):
                eval_run.select_cases(cases, "demo", holdout_only=True)

            prompts = []
            def fake(prompt, model, cwd, timeout):
                prompts.append(prompt)
                return "answer", "", 0, 1, False

            common = dict(ROOT=root, SKILLS=root / "skills", RESULTS=root / "results",
                           TRACES=root / "traces", STATS=root / "stats.md", run_opencode=fake)
            (root / "VERSION").write_text("1.2.3")
            with mock.patch.multiple(eval_run, **common), \
                    mock.patch("builtins.print") as printed:
                status = eval_run.main(["run", "demo", "--run", "--model", "agent",
                                         "--max-cases", "1",
                                         "--holdout-file", str(holdout)])
            self.assertEqual(status, 0)
            self.assertEqual(prompts, ["«Простой вопрос.»"])
            for folder, pattern in (("results", "**/*.json"), ("traces", "*.jsonl")):
                row = json.loads(next((root / folder).glob(pattern)).read_text(encoding="utf-8"))
                self.assertEqual(row["harness_version"], "1.2.3")
            output = "\n".join(call.args[0] for call in printed.call_args_list
                                if call.args and isinstance(call.args[0], str))
            self.assertIn("holdout excluded", output)
            self.assertIn("кейсов: 1", output)
            self.assertNotIn("[1]", output)
            with mock.patch.multiple(eval_run, **common), \
                    mock.patch("builtins.print"):
                status = eval_run.main(["run", "demo", "--run", "--model", "agent",
                                         "--holdout-file", str(holdout), "--holdout-only"])
            self.assertEqual(status, 0)
            self.assertEqual(prompts[-1], "«Сделай X.»")
            with mock.patch.multiple(eval_run, **common), \
                    mock.patch("builtins.print"):
                status = eval_run.main(["run", "demo", "--run", "--model", "agent",
                                         "--exclude-ids-file", str(plain_ids)])
            self.assertEqual(status, 0)
            self.assertEqual(prompts[-1], "«Сделай X.»")
            other = root / "other"
            other_skill = other / "skills" / "demo"
            other_skill.mkdir(parents=True)
            (other_skill / "SKILL.md").write_text("guide", encoding="utf-8")
            (other_skill / "evals.md").write_text(SAMPLE, encoding="utf-8")
            with mock.patch.multiple(eval_run, ROOT=other, SKILLS=other / "skills",
                                      RESULTS=other / "results", TRACES=other / "traces",
                                      STATS=other / "stats.md", run_opencode=fake), \
                    mock.patch("builtins.print") as printed:
                status = eval_run.main(["run", "demo", "--holdout-only"])
            self.assertEqual(status, 2)
            output = "\n".join(call.args[0] for call in printed.call_args_list
                                if call.args and isinstance(call.args[0], str))
            self.assertIn("holdout file missing", output)


if __name__ == "__main__":
    unittest.main()
