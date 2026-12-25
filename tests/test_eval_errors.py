import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "eval_errors.py"
spec = importlib.util.spec_from_file_location("eval_errors", TOOL)
eval_errors = importlib.util.module_from_spec(spec)
spec.loader.exec_module(eval_errors)


def make_record(base, rel, **overrides):
    record = {
        "run_id": "run-1",
        "skill": "demo",
        "case": 1,
        "title": "demo",
        "model": "provider/model",
        "judge": None,
        "exit": 0,
        "timed_out": False,
        "rubric": None,
    }
    record.update(overrides)
    path = base / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, ensure_ascii=False, indent=1),
                     encoding="utf-8")
    return path


class EvalErrorsTests(unittest.TestCase):
    def test_selects_non_pass_by_gate_exit_timeout_and_rubric(self):
        with tempfile.TemporaryDirectory() as work:
            base = Path(work)
            make_record(base, "2026-01-01/pass.json", gate="ok", exit=0,
                        rubric={"verdict": "pass", "reason": ""})
            make_record(base, "2026-01-01/skip.json", gate="skip", exit=0)
            make_record(base, "2026-01-01/fail-gate.json", gate="fail", exit=0,
                        skill="s-gate", case=2)
            make_record(base, "2026-01-01/fail-exit.json", exit=3,
                        skill="s-exit", case=3)
            make_record(base, "2026-01-01/timeout.json", timed_out=True,
                        skill="s-timeout", case=4)
            make_record(base, "2026-01-01/rubric.json", gate="ok", exit=0,
                        rubric={"verdict": "fail", "reason": "Пропущен шаг X"},
                        skill="s-rubric", case=5)
            report = eval_errors.build_report(base, 20)
            self.assertEqual(report["files"], 6)
            self.assertEqual(report["total"], 4)
            by_skill = {entry["skill"]: entry for entry in report["shown"]}
            self.assertEqual(set(by_skill),
                             {"s-gate", "s-exit", "s-timeout", "s-rubric"})
            self.assertNotIn("demo", by_skill)
            rubric = by_skill["s-rubric"]
            self.assertEqual(rubric["judge_verdict"], "fail")
            self.assertEqual(rubric["judge_reason"], "Пропущен шаг X")
            self.assertEqual(rubric["path"], "2026-01-01/rubric.json")
            self.assertIn("rubric.verdict=fail", rubric["reasons"])
            self.assertIn("exit=3", by_skill["s-exit"]["reasons"])
            self.assertIn("timed_out=true", by_skill["s-timeout"]["reasons"])
            self.assertIn("gate=fail", by_skill["s-gate"]["reasons"])
            for entry in report["shown"]:
                for key in ("skill", "case", "model", "run_id", "exit",
                            "timed_out", "gate", "judge_verdict",
                            "judge_reason", "path"):
                    self.assertIn(key, entry)

    def test_limit_default_20_and_custom_limit(self):
        with tempfile.TemporaryDirectory() as work:
            base = Path(work)
            for i in range(25):
                make_record(base, f"2026-01-01/case-{i:02d}.json",
                            gate="fail", case=i)
            default_report = eval_errors.build_report(base)
            self.assertEqual(default_report["limit"], 20)
            self.assertEqual(default_report["total"], 25)
            self.assertEqual(len(default_report["shown"]), 20)
            self.assertEqual(len(eval_errors.build_report(base, 5)["shown"]), 5)
            markdown = eval_errors.render_markdown(default_report)
            self.assertIn("сбоев: 25", markdown)
            self.assertIn("показано: 20", markdown)
            self.assertIn("Показаны первые 20 из 25", markdown)

    def test_markdown_and_jsonl_include_fields_and_escape(self):
        with tempfile.TemporaryDirectory() as work:
            base = Path(work)
            make_record(base, "d/one.json", skill="demo", case=7,
                        model="p/m", run_id="run-7", gate="fail", exit=1,
                        rubric={"verdict": "fail",
                                "reason": "a | b\nc"})
            report = eval_errors.build_report(base, 20)
            markdown = eval_errors.render_markdown(report)
            self.assertIn("# Error analysis", markdown)
            self.assertIn("| skill | case | model | run_id | exit | "
                          "timed_out | gate |", markdown)
            self.assertIn("a \\| b c", markdown)
            self.assertIn("d/one.json", markdown)
            lines = eval_errors.render_jsonl(report).splitlines()
            self.assertEqual(len(lines), 1)
            row = json.loads(lines[0])
            self.assertEqual(row["skill"], "demo")
            self.assertEqual(row["case"], 7)
            self.assertEqual(row["exit"], 1)
            self.assertEqual(row["judge_verdict"], "fail")
            self.assertEqual(row["judge_reason"], "a | b\nc")
            self.assertEqual(row["path"], "d/one.json")

    def test_missing_directory_and_no_failures(self):
        with tempfile.TemporaryDirectory() as work:
            base = Path(work)
            missing = base / "missing"
            report = eval_errors.build_report(missing, 20)
            self.assertEqual(report["files"], 0)
            self.assertEqual(report["total"], 0)
            markdown = eval_errors.render_markdown(report)
            self.assertIn("Файлов результатов не найдено", markdown)
            make_record(base, "ok.json", gate="ok")
            report = eval_errors.build_report(base, 20)
            self.assertEqual(report["total"], 0)
            self.assertIn("Сбоев не найдено",
                          eval_errors.render_markdown(report))
            self.assertEqual(eval_errors.render_jsonl(report), "")

    def test_invalid_json_files_are_skipped(self):
        with tempfile.TemporaryDirectory() as work:
            base = Path(work)
            (base / "broken.json").write_text("{broken", encoding="utf-8")
            (base / "array.json").write_text("[1, 2]", encoding="utf-8")
            make_record(base, "fail.json", gate="fail")
            report = eval_errors.build_report(base)
            self.assertEqual(report["files"], 3)
            self.assertEqual(report["total"], 1)
            self.assertEqual(len(report["invalid"]), 2)
            self.assertIn("пропущено некорректных файлов: 2",
                          eval_errors.render_markdown(report))

    def test_cli_markdown_jsonl_limit_and_sources_unchanged(self):
        with tempfile.TemporaryDirectory() as work:
            base = Path(work) / "results"
            paths = [make_record(base, f"d/case-{i}.json", gate="fail", case=i)
                     for i in range(3)]
            before = {path: path.read_bytes() for path in paths}
            md = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(TOOL),
                 "--results-dir", str(base), "--limit", "2"],
                capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(md.returncode, 0, md.stderr)
            self.assertIn("сбоев: 3", md.stdout)
            self.assertIn("показано: 2", md.stdout)
            jsonl = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(TOOL),
                 "--results-dir", str(base), "--limit", "2", "--jsonl"],
                capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(jsonl.returncode, 0, jsonl.stderr)
            rows = [json.loads(line) for line in jsonl.stdout.splitlines()
                    if line.strip()]
            self.assertEqual(len(rows), 2)
            self.assertEqual(before, {path: path.read_bytes() for path in paths})
            missing = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(TOOL),
                 "--results-dir", str(Path(work) / "nope")],
                capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(missing.returncode, 0)
            self.assertIn("не найдено", missing.stdout)
            bad = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(TOOL),
                 "--results-dir", str(base), "--limit", "0"],
                capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(bad.returncode, 2)
            self.assertIn("limit", bad.stderr.lower())


if __name__ == "__main__":
    unittest.main()
