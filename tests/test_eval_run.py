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

    def test_usage_requires_real_event(self):
        measure = eval_run.measured_usage
        self.assertIsNone(measure('{"input_tokens":500,"output_tokens":10}'))
        self.assertIsNone(measure('{"usage":{"input_tokens":true,"output_tokens":2}}'))
        self.assertEqual(measure('{"usage":{"prompt_tokens":0,"completion_tokens":0}}'), (0, 0))
        step = '{"type":"step_finish","part":{"id":"a","tokens":{"input":7,"output":2}}}'
        self.assertEqual(measure("\n".join([step, step, step.replace('"a"', '"b"')])), (14, 4))
        self.assertIsNone(measure(step+'\n{"type":"step_finish"}'))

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


if __name__ == "__main__":
    unittest.main()
