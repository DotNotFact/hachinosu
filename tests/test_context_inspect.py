import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "context_inspect.py"
spec = importlib.util.spec_from_file_location("context_inspect", TOOL)
context_inspect = importlib.util.module_from_spec(spec)
spec.loader.exec_module(context_inspect)

PARTS_EXPORT = {"messages": [
    {"info": {"role": "user"}, "parts": [{"type": "text", "text": "hello"}]},
    {"info": {"role": "assistant"}, "parts": [
        {"type": "text", "text": "checking"},
        {"type": "tool", "callID": "call-1", "tool": "read",
         "state": {"output": "tool output " * 50}},
    ]},
    {"info": {"role": "user"}, "parts": [{"type": "text", "text": "next"}]},
]}

FLAT_EXPORT = {"messages": [
    {"type": "system", "text": "system text"},
    {"type": "user", "text": "old question"},
    {"type": "assistant", "content": [
        {"type": "reasoning", "text": "hidden reasoning"},
        {"type": "text", "text": "assistant answer"},
        {"type": "tool", "id": "call-1", "name": "read",
         "state": {"status": "completed",
                   "content": [{"type": "text", "text": "tool result " * 100}]}},
        {"type": "tool", "id": "call-2", "name": "bash",
         "state": {"status": "error", "error": "error text"}},
    ]},
    {"type": "compaction", "summary": "summary text"},
    {"type": "model-switched", "model": "x"},
    {"type": "idle", "outcome": "done"},
]}


def run_tool(*args):
    return subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(TOOL), *map(str, args)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)


class ContextInspectTest(unittest.TestCase):
    def test_inspect_parses_parts_and_flat_exports(self):
        parts = context_inspect.inspect_export(PARTS_EXPORT)
        self.assertEqual(parts["format"], "opencode-parts")
        self.assertEqual(parts["messages"], 5)
        self.assertEqual(parts["tool_outputs"], 1)
        self.assertGreater(parts["tokens"], 0)
        self.assertEqual(parts["tokens"], parts["tokens_estimate"])
        self.assertEqual(parts["sections"], list(context_inspect.compaction.SECTIONS))
        self.assertIn("Goal", parts["sections"])
        self.assertEqual(parts["roles"], {"assistant": 2, "tool": 1, "user": 2})

        flat = context_inspect.inspect_export(FLAT_EXPORT)
        self.assertEqual(flat["format"], "opencode-flat")
        self.assertEqual(flat["messages"], 8)
        self.assertEqual(flat["tool_outputs"], 2)
        self.assertEqual(flat["tool_calls"], 2)
        self.assertGreater(flat["tokens"], parts["tokens"])

    def test_cut_tail_are_pair_safe_and_threshold_is_explicit(self):
        result = context_inspect.inspect_export(FLAT_EXPORT, budget=10)
        self.assertEqual(result["cut"] + result["tail"], result["messages"])
        self.assertTrue(result["pair_boundary"])
        self.assertGreater(result["cut"], 0)
        self.assertLess(result["tail"], result["messages"])
        self.assertGreaterEqual(result["tail_tokens"], 0)

        bounded = context_inspect.inspect_export(FLAT_EXPORT, budget=0)
        self.assertEqual(bounded["tail"], 0)
        self.assertTrue(bounded["pair_boundary"])

        no_window = context_inspect.inspect_export(FLAT_EXPORT)
        self.assertIsNone(no_window["threshold"])
        self.assertIsNone(no_window["would_compact"])
        small_window = context_inspect.inspect_export(FLAT_EXPORT, window=10, reserve=2)
        self.assertEqual(small_window["threshold"], 8)
        self.assertTrue(small_window["would_compact"])

    def test_cli_json_and_text_output(self):
        with tempfile.TemporaryDirectory() as work:
            source = Path(work) / "session.json"
            source.write_text(json.dumps(PARTS_EXPORT), encoding="utf-8")
            result = run_tool(source, "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual(data["messages"], 5)
            self.assertEqual(data["tool_outputs"], 1)
            self.assertIn("cut", data)
            self.assertIn("tail", data)
            self.assertEqual(data["sections"], list(context_inspect.compaction.SECTIONS))
            self.assertIsNone(data["transcript"])

            text = run_tool(source)
            self.assertEqual(text.returncode, 0, text.stderr)
            for marker in ("messages: 5", "tokens:", "cut:", "tail:", "sections:", "tool_outputs: 1"):
                self.assertIn(marker, text.stdout)

    def test_write_transcript_only_creates_new_file(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            source = root / "session.json"
            source.write_text(json.dumps(FLAT_EXPORT), encoding="utf-8")
            original = source.read_bytes()
            target = root / "transcript.json"

            result = run_tool(source, "--json", "--write-transcript", target)
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual(Path(data["transcript"]), target)
            transcript = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(len(transcript), 8)
            dumped = json.dumps(transcript, ensure_ascii=False)
            self.assertIn("old question", dumped)
            self.assertIn("tool result", dumped)
            self.assertIn("error text", dumped)
            self.assertEqual(source.read_bytes(), original)

            saved = target.read_bytes()
            again = run_tool(source, "--write-transcript", target)
            self.assertEqual(again.returncode, 2)
            self.assertIn("context_inspect failed", again.stderr)
            self.assertEqual(target.read_bytes(), saved)

            to_source = run_tool(source, "--write-transcript", source)
            self.assertEqual(to_source.returncode, 2)
            self.assertEqual(source.read_bytes(), original)

    def test_invalid_input_returns_2(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            bad_json = root / "bad.json"
            bad_json.write_text("{not json", encoding="utf-8")
            bad_shape = root / "bad-shape.json"
            bad_shape.write_text(json.dumps({"messages": [{"type": "unknown"}]}), encoding="utf-8")
            missing = root / "missing.json"
            for path in (bad_json, bad_shape, missing):
                result = run_tool(path, "--json")
                self.assertEqual(result.returncode, 2, path)
                self.assertIn("context_inspect failed", result.stderr)
            reserve_only = run_tool(bad_shape, "--reserve", "1")
            self.assertEqual(reserve_only.returncode, 2)

    def test_hachi_wires_context_command(self):
        hachi = (ROOT / "tools" / "hachi.ps1").read_text(encoding="utf-8")
        self.assertIn("'context'", hachi)
        self.assertIn("tools/context_inspect.py", hachi)
        self.assertIn("hachi context <export>", hachi)


if __name__ == "__main__":
    unittest.main()
