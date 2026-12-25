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


if __name__ == "__main__":
    unittest.main()
