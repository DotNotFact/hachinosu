import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "tools" / "trace-check.py"

GOOD = {
    "ts": "2026-12-16T12:00:00Z",
    "session": "opencode",
    "task": "demo",
    "round": 1,
    "model": "subq/subq-savant-1.4",
    "tokens_in": 1000,
    "tokens_out": 200,
    "gate": "ok",
    "outcome": "continue",
    "skills_loaded": ["repo-navigator"],
}


def run(path):
    return subprocess.run([sys.executable, str(TOOL), str(path)], capture_output=True, text=True)


class TraceCheckTest(unittest.TestCase):
    def write(self, root, lines):
        path = root / "t.jsonl"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def test_valid_line_passes(self):
        with tempfile.TemporaryDirectory() as td:
            path = self.write(Path(td), [json.dumps(GOOD, ensure_ascii=False)])
            result = run(path)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_missing_required_field_fails(self):
        with tempfile.TemporaryDirectory() as td:
            bad = dict(GOOD)
            del bad["tokens_out"]
            path = self.write(Path(td), [json.dumps(bad)])
            self.assertEqual(run(path).returncode, 1)

    def test_unknown_outcome_fails(self):
        with tempfile.TemporaryDirectory() as td:
            bad = dict(GOOD, outcome="finished")
            path = self.write(Path(td), [json.dumps(bad)])
            self.assertEqual(run(path).returncode, 1)

    def test_invalid_json_fails(self):
        with tempfile.TemporaryDirectory() as td:
            path = self.write(Path(td), ["{not json"])
            self.assertEqual(run(path).returncode, 1)

    def test_negative_tokens_fail(self):
        with tempfile.TemporaryDirectory() as td:
            bad = dict(GOOD, tokens_in=-5)
            path = self.write(Path(td), [json.dumps(bad)])
            self.assertEqual(run(path).returncode, 1)

    def test_empty_file_passes(self):
        with tempfile.TemporaryDirectory() as td:
            path = self.write(Path(td), [])
            self.assertEqual(run(path).returncode, 0)


if __name__ == "__main__":
    unittest.main()
