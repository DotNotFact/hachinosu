import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import eval_golden

SAMPLE = """# Evals: demo

### Кейс 1: явный вызов
**prompt:** «Сделай X.»
**expected:**
- [ ] Пункт A
**fail-признаки:**
- Сделал Y
"""


class EvalGoldenTests(unittest.TestCase):
    def test_write_check_stats_and_drift(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            skill = root / "skills" / "demo"
            skill.mkdir(parents=True)
            (skill / "evals.md").write_text(SAMPLE, encoding="utf-8")
            out = root / "evals" / "golden" / "cases.jsonl"
            cases = eval_golden.build_cases(root)
            self.assertEqual(len(cases), 1)
            self.assertEqual(cases[0]["id"], "demo#1")
            self.assertEqual(cases[0]["type"], "skill")
            self.assertEqual(cases[0]["source"], "skills/demo/evals.md")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(eval_golden.main(["write", "--root", str(root),
                                                    "--output", str(out)]), 0)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(eval_golden.main(["check", "--root", str(root),
                                                    "--output", str(out)]), 0)
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                self.assertEqual(eval_golden.main(["stats", "--root", str(root)]), 0)
            stats = json.loads(buf.getvalue())
            self.assertEqual(stats, {"cases": 1, "skills": 1, "by_skill": {"demo": 1}})
            (skill / "evals.md").write_text(
                SAMPLE + "\n### Кейс 2: новый\n**prompt:** «Ещё.»\n**expected:**\n- [ ] B\n",
                encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(eval_golden.main(["check", "--root", str(root),
                                                    "--output", str(out)]), 1)


def make_multi_root(root):
    for skill, count in (("alpha", 3), ("beta", 2)):
        folder = root / "skills" / skill
        folder.mkdir(parents=True, exist_ok=True)
        lines = [f"# Evals: {skill}"]
        for number in range(1, count + 1):
            lines.extend([
                f"### Кейс {number}: кейс {skill} {number}",
                f"**prompt:** «Промпт {skill} {number}.»",
                "**expected:**",
                "- [ ] Пункт A",
                "**fail-признаки:**",
                "- Сделал Y",
                "",
            ])
        (folder / "evals.md").write_text("\n".join(lines), encoding="utf-8")


def read_ids(path):
    return [json.loads(line)["id"] for line in Path(path).read_text(encoding="utf-8").splitlines()
            if line.strip()]


class EvalGoldenHoldoutTests(unittest.TestCase):
    def test_deterministic_split_every_and_ids(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            make_multi_root(root)
            cases = eval_golden.build_cases(root)
            self.assertEqual([row["id"] for row in cases],
                             ["alpha#1", "alpha#2", "alpha#3", "beta#1", "beta#2"])
            visible, holdout = eval_golden.split_cases(cases, holdout_every=2)
            self.assertEqual([row["id"] for row in holdout], ["alpha#2", "beta#1"])
            self.assertEqual([row["id"] for row in visible], ["alpha#1", "alpha#3", "beta#2"])
            visible_again, holdout_again = eval_golden.split_cases(
                eval_golden.build_cases(root), holdout_every=2)
            self.assertEqual(visible_again, visible)
            self.assertEqual(holdout_again, holdout)
            visible, holdout = eval_golden.split_cases(cases, holdout_ids=["beta#2", "alpha#1"])
            self.assertEqual([row["id"] for row in holdout], ["alpha#1", "beta#2"])
            self.assertEqual([row["id"] for row in visible],
                             ["alpha#2", "alpha#3", "beta#1"])
            visible, holdout = eval_golden.split_cases(cases)
            self.assertEqual(len(visible), 5)
            self.assertEqual(holdout, [])
            with self.assertRaises(ValueError):
                eval_golden.split_cases(cases, holdout_every=2, holdout_ids=["alpha#1"])
            with self.assertRaises(ValueError):
                eval_golden.split_cases(cases, holdout_ids=["missing#1"])
            with self.assertRaises(ValueError):
                eval_golden.split_cases(cases, holdout_every=0)

    def test_write_check_holdout_files_and_drift(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            make_multi_root(root)
            cases_out = root / "evals" / "golden" / "cases.jsonl"
            holdout_out = root / "evals" / "golden" / "holdout.jsonl"
            args = ["write", "--root", str(root), "--output", str(cases_out),
                    "--holdout-output", str(holdout_out), "--holdout-every", "2"]
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(eval_golden.main(args), 0)
            self.assertEqual(read_ids(cases_out), ["alpha#1", "alpha#3", "beta#2"])
            self.assertEqual(read_ids(holdout_out), ["alpha#2", "beta#1"])
            first_cases = cases_out.read_bytes()
            first_holdout = holdout_out.read_bytes()
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(eval_golden.main(args), 0)
            self.assertEqual(cases_out.read_bytes(), first_cases)
            self.assertEqual(holdout_out.read_bytes(), first_holdout)
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                self.assertEqual(eval_golden.main([
                    "check", "--root", str(root), "--output", str(cases_out),
                    "--holdout-output", str(holdout_out)]), 0)
            self.assertIn("in sync: 5 cases (3 visible + 2 holdout)", buf.getvalue())
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(eval_golden.main([
                    "check", "--root", str(root), "--output", str(cases_out),
                    "--holdout-output", str(holdout_out), "--holdout-every", "2"]), 0)
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(eval_golden.main([
                    "check", "--root", str(root), "--output", str(cases_out),
                    "--holdout-output", str(holdout_out), "--holdout-every", "3"]), 1)
            self.assertIn("holdout split is out of date", err.getvalue())

            rows = holdout_out.read_text(encoding="utf-8").splitlines()
            holdout_out.write_text("\n".join(rows[:-1]) + "\n", encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(eval_golden.main([
                    "check", "--root", str(root), "--output", str(cases_out),
                    "--holdout-output", str(holdout_out)]), 1)
            self.assertIn("out of date", err.getvalue())
            self.assertIn("missing", err.getvalue())
            holdout_out.write_bytes(first_holdout)

            with contextlib.redirect_stdout(io.StringIO()) as buf:
                self.assertEqual(eval_golden.main([
                    "check", "--root", str(root), "--output", str(cases_out)]), 0)
            self.assertIn("(3 visible + 2 holdout)", buf.getvalue())

            alpha = root / "skills" / "alpha" / "evals.md"
            alpha.write_text(
                alpha.read_text(encoding="utf-8")
                + "\n### Кейс 4: новый\n**prompt:** «Ещё.»\n**expected:**\n- [ ] B\n",
                encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(eval_golden.main([
                    "check", "--root", str(root), "--output", str(cases_out),
                    "--holdout-output", str(holdout_out)]), 1)
            self.assertIn("alpha#4", err.getvalue())

            missing = root / "evals" / "golden" / "missing-holdout.jsonl"
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(eval_golden.main([
                    "check", "--root", str(root), "--output", str(cases_out),
                    "--holdout-output", str(missing)]), 1)
            self.assertIn("holdout set missing", err.getvalue())

    def test_write_holdout_ids_and_default_sibling_path(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            make_multi_root(root)
            cases_out = root / "custom" / "cases.jsonl"
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(eval_golden.main([
                    "write", "--root", str(root), "--output", str(cases_out),
                    "--holdout-ids", "alpha#1,beta#2"]), 0)
            holdout_out = root / "custom" / "holdout.jsonl"
            self.assertTrue(holdout_out.is_file())
            self.assertEqual(read_ids(holdout_out), ["alpha#1", "beta#2"])
            self.assertEqual(read_ids(cases_out), ["alpha#2", "alpha#3", "beta#1"])
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(eval_golden.main([
                    "check", "--root", str(root), "--output", str(cases_out),
                    "--holdout-output", str(holdout_out)]), 0)


if __name__ == "__main__":
    unittest.main()
