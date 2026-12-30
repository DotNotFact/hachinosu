import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "tools" / "opencode-checkpoint" / "index.js"
COMPACTION = ROOT / "tools" / "compaction.py"


class OpenCodeCheckpointPluginTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "AGENTS.md").write_text("canon", encoding="utf-8")
        (self.root / "CLAUDE.md").write_text("adapter", encoding="utf-8")

    def write_script(self, name, body):
        path = self.root / name
        path.write_text(body, encoding="utf-8")
        return path

    def run_hook(self, script=COMPACTION, messages=None, session_id="ses_test",
                 system=None, timeout_ms=None, calls=1):
        messages = messages or [
            {"type": "user", "text": "secret prompt"},
            {"type": "assistant", "content": [
                {"type": "text", "text": "assistant secret"},
                {"type": "tool", "id": "call-1", "name": "read",
                 "state": {"status": "completed",
                           "content": [{"type": "text", "text": "secret tool output"}]}},
            ]},
        ]
        system = [] if system is None else system
        options = {}
        if timeout_ms is not None:
            options["timeoutMs"] = timeout_ms
        harness = self.root / "harness.mjs"
        harness.write_text(
            "import plugin from " + json.dumps(PLUGIN.as_uri()) + ";\n"
            "const [root, script, python, sessionID, messagesJson, systemJson, optionsJson, calls] = process.argv.slice(2);\n"
            "let callback = null;\n"
            "const ctx = {\n"
            "  location: { directory: root },\n"
            "  options: { compactionScript: script, python, ...JSON.parse(optionsJson) },\n"
            "  session: { hook: async (name, cb) => {\n"
            "    if (name === 'compaction') callback = cb;\n"
            "    return { dispose: async () => {} };\n"
            "  } },\n"
            "};\n"
            "await plugin.setup(ctx);\n"
            "const systems = [];\n"
            "for (let i = 0; i < Number(calls); i++) {\n"
            "  const event = { sessionID, system: JSON.parse(systemJson), messages: JSON.parse(messagesJson) };\n"
            "  await callback(event);\n"
            "  systems.push(event.system);\n"
            "}\n"
            "console.log(JSON.stringify({ system: systems[systems.length - 1], systems }));\n",
            encoding="utf-8",
        )
        return subprocess.run(
            ["node", str(harness), str(self.root), str(script), sys.executable, session_id,
             json.dumps(messages), json.dumps(system), json.dumps(options), str(calls)],
            capture_output=True, text=True, encoding="utf-8", cwd=str(self.root),
            check=False, timeout=120)

    def test_hook_writes_checkpoint_and_adds_system_note(self):
        proc = self.run_hook()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        output = json.loads(proc.stdout)
        self.assertEqual(len(output["system"]), 1)
        note = output["system"][0]["text"]
        self.assertIn("## Hachinosu deterministic checkpoint", note)
        self.assertIn("checkpoint.md", note)
        self.assertIn("не проверено", note)
        self.assertNotIn("secret", note)
        checkpoints = list((self.root / "state" / "checkpoints" / "opencode").iterdir())
        self.assertEqual(len(checkpoints), 1)
        checkpoint = checkpoints[0]
        self.assertTrue((checkpoint / "checkpoint.json").is_file())
        self.assertTrue((checkpoint / "checkpoint.md").is_file())
        tail = [json.loads(line) for line in
                (checkpoint / "tail.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertNotIn("secret", json.dumps(tail))
        self.assertTrue(all("content" not in row or row["content"] == "" for row in tail))
        calls = [row for row in tail if "tool_calls" in row]
        results = [row for row in tail if row.get("tool_call_id") == "call-1"]
        self.assertEqual(calls[0]["tool_calls"][0]["id"], "call-1")
        self.assertEqual(len(results), 1)
        self.assertEqual((self.root / "AGENTS.md").read_text(encoding="utf-8"), "canon")
        self.assertEqual((self.root / "CLAUDE.md").read_text(encoding="utf-8"), "adapter")

    def test_missing_script_leaves_compaction_untouched(self):
        proc = self.run_hook(script=self.root / "missing.py")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["system"], [])
        self.assertFalse((self.root / "state").exists())

    def test_only_agents_md_creates_checkpoint(self):
        (self.root / "CLAUDE.md").unlink()
        proc = self.run_hook()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        output = json.loads(proc.stdout)
        self.assertEqual(len(output["system"]), 1)
        self.assertIn("## Hachinosu deterministic checkpoint", output["system"][0]["text"])
        checkpoints = list((self.root / "state" / "checkpoints" / "opencode").iterdir())
        self.assertEqual(len(checkpoints), 1)
        metadata = json.loads((checkpoints[0] / "checkpoint.json").read_text(encoding="utf-8"))
        self.assertEqual([row["path"] for row in metadata["protected"]], ["AGENTS.md"])

    def test_nonzero_exit_logs_reason_and_cleans_output(self):
        script = self.write_script(
            "fail_nonzero.py",
            "import pathlib, sys\n"
            "out = pathlib.Path(sys.argv[sys.argv.index('--output') + 1])\n"
            "out.mkdir(parents=True)\n"
            "sys.stderr.write('boom failure reason\\n')\n"
            "sys.exit(3)\n")
        proc = self.run_hook(script=script)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["system"], [])
        self.assertIn("boom failure reason", proc.stderr)
        self.assertIn("exit 3", proc.stderr)
        self.assertFalse((self.root / "state").exists())

    def test_invalid_json_logs_reason_and_cleans_output(self):
        script = self.write_script(
            "bad_json.py",
            "import pathlib, sys\n"
            "out = pathlib.Path(sys.argv[sys.argv.index('--output') + 1])\n"
            "out.mkdir(parents=True)\n"
            "print('not json')\n")
        proc = self.run_hook(script=script)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["system"], [])
        self.assertIn("invalid JSON", proc.stderr)
        self.assertFalse((self.root / "state").exists())

    def test_empty_summary_is_warned_and_cleans_output(self):
        script = self.write_script(
            "empty_summary.py",
            "import pathlib, sys\n"
            "out = pathlib.Path(sys.argv[sys.argv.index('--output') + 1])\n"
            "out.mkdir(parents=True)\n"
            "print('{\"summary\": \"\"}')\n")
        proc = self.run_hook(script=script)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["system"], [])
        self.assertIn("empty summary", proc.stderr)
        self.assertFalse((self.root / "state").exists())

    def test_timeout_is_warned_and_cleans_output(self):
        script = self.write_script(
            "slow.py",
            "import pathlib, sys, time\n"
            "out = pathlib.Path(sys.argv[sys.argv.index('--output') + 1])\n"
            "out.mkdir(parents=True)\n"
            "time.sleep(10)\n")
        proc = self.run_hook(script=script, timeout_ms=1000)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["system"], [])
        self.assertIn("timeout", proc.stderr)
        self.assertFalse((self.root / "state").exists())

    def test_non_array_system_is_warned_without_crash(self):
        proc = self.run_hook(system="not-an-array")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        output = json.loads(proc.stdout)
        self.assertEqual(output["system"], "not-an-array")
        self.assertIn("event.system is not an array", proc.stderr)
        checkpoints = list((self.root / "state" / "checkpoints" / "opencode").iterdir())
        self.assertEqual(len(checkpoints), 1)
        self.assertTrue((checkpoints[0] / "checkpoint.json").is_file())

    def test_multiple_failures_are_all_logged(self):
        script = self.write_script(
            "fail_twice.py",
            "import pathlib, sys\n"
            "root = pathlib.Path(sys.argv[sys.argv.index('--root') + 1])\n"
            "counter = root / 'counter.txt'\n"
            "count = int(counter.read_text()) + 1 if counter.exists() else 1\n"
            "counter.write_text(str(count))\n"
            "sys.stderr.write(f'failure {count}\\n')\n"
            "sys.exit(2)\n")
        proc = self.run_hook(script=script, calls=2)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        output = json.loads(proc.stdout)
        self.assertEqual(output["systems"], [[], []])
        self.assertIn("failure 1", proc.stderr)
        self.assertIn("failure 2", proc.stderr)
        self.assertEqual(proc.stderr.count("[hachinosu-checkpoint] checkpoint skipped:"), 2)
        self.assertFalse((self.root / "state").exists())


if __name__ == "__main__":
    unittest.main()
