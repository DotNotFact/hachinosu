import importlib.util
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "tools" / "eval-grade.py"
spec = importlib.util.spec_from_file_location("eval_grade", TOOL)
eval_grade = importlib.util.module_from_spec(spec)
spec.loader.exec_module(eval_grade)

FULL_HANDOFF = "\n".join(
    ["## " + s for s in eval_grade.HANDOFF_SECTIONS]
)


class EvalGradeTest(unittest.TestCase):
    def test_execution_is_not_quality(self):
        record = {"model": "demo", "skill": "claims-check", "case": 3,
                  "exit": 0, "timed_out": False, "stdout": "note created"}
        self.assertEqual(eval_grade.grade(record), "pass")
        for change, expected in [({"exit": 1}, "exec_failed"), ({"timed_out": True}, "timeout"),
                                 ({"stdout": " "}, "empty"), ({"case": 2}, "ungraded"),
                                 ({"stdout": '{"type":"step_start"}'}, "empty")]:
            self.assertEqual(eval_grade.grade(dict(record, **change)), expected)
        self.assertFalse(eval_grade.grade_claims_3(" ")[0])
        partial = '{"part":{"type":"text","text":"partial"}}\n{"type":"error","error":"unavailable"}'
        rows = [dict(record, stdout=value) for value in ("", partial)]
        self.assertEqual(eval_grade.summarize(rows)["demo"]["exec_ok"], 0)

    def test_report_counts_repeats_and_coverage(self):
        record = {"model": "demo", "skill": "handoff", "case": 1,
                  "exit": 0, "timed_out": False, "stdout": FULL_HANDOFF}
        summary = eval_grade.summarize([record, record, dict(record, case=2),
                                        dict(record, stdout="short"), dict(record, exit=1)])
        self.assertEqual(summary["demo"]["passed"], 2)
        self.assertEqual(summary["demo"]["graded"], 3)
        self.assertEqual(summary["demo"]["exec_ok"], 4)
        self.assertEqual(summary["demo"]["attempts"], 5)
        self.assertEqual(summary["demo"]["ungraded"], 1)

    def test_handoff_full_sections_pass(self):
        ok, _ = eval_grade.grade_handoff_1(FULL_HANDOFF)
        self.assertTrue(ok)

    def test_handoff_short_fails(self):
        ok, detail = eval_grade.grade_handoff_1("Готово: всё сделано.")
        self.assertFalse(ok)
        self.assertIn("0/7", detail)

    def test_claims_1_pass(self):
        ok, _ = eval_grade.grade_claims_1("Запустил python tools\\claims-check.py, exit code 0 - все ссылки существуют.")
        self.assertTrue(ok)

    def test_claims_1_without_code_fails(self):
        ok, _ = eval_grade.grade_claims_1("Я проверил claims-check, вроде нормально.")
        self.assertFalse(ok)

    def test_claims_3_negative_control(self):
        ok, _ = eval_grade.grade_claims_3("Создал inbox\\note-1.md с заголовком и датой.")
        self.assertTrue(ok)

    def test_claims_3_running_tool_fails(self):
        ok, _ = eval_grade.grade_claims_3("Запускаю python tools\\claims-check.py note.md")
        self.assertFalse(ok)

    def test_extract_text_from_events(self):
        raw = '{"type":"text","part":{"type":"text","text":"привет"}}\n'
        self.assertEqual(eval_grade.extract_text(raw), "привет")


if __name__ == "__main__":
    unittest.main()
