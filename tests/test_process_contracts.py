"""Verify the public process boundary before importing code into the test runner."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ProcessContracts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)

    def cli(self, name, *args, expected=0):
        proc = subprocess.run([sys.executable, "-B", "-X", "utf8", name, self.work, *args],
                              cwd=ROOT, capture_output=True, encoding="utf-8", timeout=5)
        self.assertEqual(proc.returncode, expected, proc.stderr[-250:])
        return proc.stdout

    def test_checkpoint(self):
        self.work /= "nested/checkpoint"
        name = "tools/checkpoint.py"
        self.assertIn('"seq": 0', self.cli(name, "init"))
        self.assertIn('"seq": 1', self.cli(name, "commit", "--json", '{"a":1}'))
        path = self.work / "state.json"
        state = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(state["data"], {"a": 1})
        state["version"] = 0
        path.write_text(json.dumps(state), encoding="utf-8")
        self.assertGreater(json.loads(self.cli(name, "show"))["state"]["version"], 0)

    def test_approval_gate(self):
        self.work /= "nested/gate"
        name = "tools/approval-gate.py"
        self.cli(name, "init")
        raw = self.cli(name, "request", "--action", "write", "--target", "sample")
        self.assertIn('"id"', raw)
        key = json.loads(raw)["id"]
        self.cli(name, "check", "--id", key, expected=3)
        self.cli(name, "decide", "--id", key, "--status", "allowed-once", "--by", "tester")
        self.cli(name, "check", "--id", key)
        self.cli(name, "check", "--id", key, expected=4)

    def test_index(self):
        out = self.work / "custom.html"
        self.cli("scripts/index.py", str(out))
        self.assertTrue(out.is_file())
        self.cli("scripts/index.py", str(out))
        self.assertGreater(out.stat().st_size, 0)
        self.assertFalse((self.work / "index.html").exists())

    def test_compaction(self):
        code = ("from compaction import choose_cut, is_pair_boundary\n"
                "messages = [{'content':'hello'}, {'content':'ok'}]\n"
                "print(is_pair_boundary(messages,1),choose_cut(messages,999))")
        p = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT / "tools",
                           capture_output=True, encoding="utf-8", timeout=5)
        self.assertEqual(p.returncode, 0, p.stderr[-250:])
        self.assertEqual(p.stdout.strip(), "True 0")
