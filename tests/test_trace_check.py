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
    def test_optional_identity(self):
        with tempfile.TemporaryDirectory() as td:
            for size in (40, 64):
                row = dict(GOOD, commit="a" * size, harness_version="0.3.0")
                self.assertEqual(run(self.write(Path(td), [json.dumps(row)])).returncode, 0)
            for change in ({"commit": "a" * 41}, {"commit": None}, {"commit": "x"*40},
                           {"harness_version": "v1"}, {"harness_version": 1}):
                self.assertNotEqual(run(self.write(Path(td), [json.dumps({**GOOD, **change})])).returncode, 0)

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

    def test_optional_cache_and_cost_fields(self):
        with tempfile.TemporaryDirectory() as td:
            good = dict(GOOD, cache_read_tokens=100, cache_write_tokens=0,
                        cache_hit_ratio=0.5, usd=0.0)
            path = self.write(Path(td), [json.dumps(good)])
            self.assertEqual(run(path).returncode, 0)
            nulls = dict(GOOD, cache_hit_ratio=None, usd=None)
            path = self.write(Path(td), [json.dumps(nulls)])
            self.assertEqual(run(path).returncode, 0)
            for bad in (dict(good, cache_read_tokens=-1), dict(good, cache_hit_ratio=1.5),
                        dict(good, usd=-1)):
                path = self.write(Path(td), [json.dumps(bad)])
                self.assertEqual(run(path).returncode, 1)

    def test_empty_file_passes(self):
        with tempfile.TemporaryDirectory() as td:
            path = self.write(Path(td), [])
            self.assertEqual(run(path).returncode, 0)

    def test_optional_skill_hashes_field(self):
        with tempfile.TemporaryDirectory() as td:
            good = dict(GOOD, skill_hashes={
                "skills/repo-navigator/SKILL.md": "a" * 64,
                "skills/claims-check/SKILL.md": "0123456789abcdef" * 4,
            })
            path = self.write(Path(td), [json.dumps(good)])
            self.assertEqual(run(path).returncode, 0)
            empty = dict(GOOD, skill_hashes={})
            path = self.write(Path(td), [json.dumps(empty)])
            self.assertEqual(run(path).returncode, 0)
            bad_values = [
                dict(GOOD, skill_hashes=["not", "dict"]),
                dict(GOOD, skill_hashes={"skills/a/SKILL.md": "A" * 64}),
                dict(GOOD, skill_hashes={"skills/a/SKILL.md": "a" * 63}),
                dict(GOOD, skill_hashes={"skills/a/SKILL.md": "g" * 64}),
                dict(GOOD, skill_hashes={"skills/a/SKILL.md": 1}),
                dict(GOOD, skill_hashes={"": "a" * 64}),
            ]
            for bad in bad_values:
                with self.subTest(bad=bad):
                    path = self.write(Path(td), [json.dumps(bad)])
                    self.assertEqual(run(path).returncode, 1)


if __name__ == "__main__":
    unittest.main()
