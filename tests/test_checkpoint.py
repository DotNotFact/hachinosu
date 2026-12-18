import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "tools" / "checkpoint.py"
spec = importlib.util.spec_from_file_location("checkpoint", TOOL)
checkpoint = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checkpoint)


class CheckpointTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "state"
        self.cp = checkpoint.Checkpoint(self.dir)

    def tearDown(self):
        self.tmp.cleanup()

    def test_incompatible_version_diagnostic(self):
        self.cp.init()
        newer = checkpoint.SCHEMA_VERSION + 1
        self.cp.state_path.write_text(json.dumps({"version": newer}), encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, f"{newer} > {checkpoint.SCHEMA_VERSION}"):
            self.cp.load()

    def test_init_creates_versioned_state(self):
        state = self.cp.init()
        self.assertEqual(state["version"], checkpoint.SCHEMA_VERSION)
        self.assertEqual(state["seq"], 0)

    def test_commit_persists_and_increments_seq(self):
        self.cp.init()
        self.cp.commit({"goal": "a"})
        state = self.cp.commit({"goal": "b"})
        self.assertEqual(state["seq"], 2)
        self.assertEqual(self.cp.load()["data"], {"goal": "b"})

    def test_pending_does_not_change_committed(self):
        self.cp.init()
        self.cp.commit({"goal": "a"})
        self.cp.pending({"step": "in progress"})
        self.assertEqual(self.cp.load()["data"], {"goal": "a"})
        self.assertEqual(self.cp.open_pending(), [{"step": "in progress"}])
        self.cp.release()
        self.assertEqual(self.cp.open_pending(), [])

    def test_commit_clears_pending(self):
        self.cp.init()
        self.cp.pending({"step": "x"})
        self.cp.commit({"goal": "done"})
        self.assertEqual(self.cp.open_pending(), [])

    def test_torn_journal_line_ignored(self):
        self.cp.init()
        self.cp.pending({"step": "x"})
        with self.cp.journal_path.open("a", encoding="utf-8") as fh:
            fh.write('{"seq": 0, "op": "pend')
        self.assertEqual(self.cp.open_pending(), [{"step": "x"}])

    def test_future_schema_rejected(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "state.json").write_text(json.dumps({"version": 999, "seq": 0, "data": {}}), encoding="utf-8")
        with self.assertRaises(RuntimeError):
            self.cp.load()

    def test_resume_after_lost_journal(self):
        self.cp.init()
        self.cp.commit({"goal": "a"})
        self.cp.journal_path.unlink()
        self.assertEqual(self.cp.load()["data"], {"goal": "a"})
        self.assertEqual(self.cp.open_pending(), [])

    def test_cli_roundtrip(self):
        run = lambda *args: subprocess.run(
            [sys.executable, "-X", "utf8", str(TOOL), str(self.dir), *args],
            capture_output=True, encoding="utf-8"
        )
        self.assertEqual(run("init").returncode, 0)
        self.assertEqual(run("commit", "--json", '{"goal": "cli"}').returncode, 0)
        out = run("show")
        self.assertEqual(out.returncode, 0)
        self.assertIn('"cli"', out.stdout)
        written = run("commit", "--json", '{"goal":"обзор"}')
        self.assertIn("обзор", written.stdout)
        for action in ("init", "show", "resume"):
            result = run(action)
            self.assertEqual(result.returncode, 0)
            self.assertIn("обзор", result.stdout)

    def test_second_checkpoint_on_same_dir_ok(self):
        self.cp.init()
        self.cp.commit({"goal": "a"})
        again = checkpoint.Checkpoint(self.dir)
        self.assertEqual(again.load()["data"], {"goal": "a"})

    def test_state_and_journal_keep_utf8(self):
        self.cp.init()
        self.cp.commit({"goal": "цель"})
        self.assertIn("цель", self.cp.state_path.read_text(encoding="utf-8"))
        self.assertIn("цель", self.cp.journal_path.read_text(encoding="utf-8"))

    def test_cli_pending_and_release(self):
        run = lambda *args: subprocess.run(
            [sys.executable, str(TOOL), str(self.dir), *args], capture_output=True, text=True
        )
        self.cp.init()
        self.assertEqual(run("pending", "--json", '{"step": "x"}').returncode, 0)
        self.assertIn("step", run("show").stdout)
        released = run("release")
        self.assertIn("pending снят", released.stdout)
        self.assertNotIn("in progress", run("show").stdout)

    def test_nested_dir_created(self):
        nested = Path(self.tmp.name) / "x" / "y"
        cp = checkpoint.Checkpoint(nested)
        cp.init()
        self.assertTrue((nested / "state.json").exists())

    def test_old_schema_migrated(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "state.json").write_text(json.dumps({"version": 0, "data": {"goal": "old"}}), encoding="utf-8")
        state = self.cp.load()
        self.assertEqual(state["version"], checkpoint.SCHEMA_VERSION)
        self.assertEqual(state["seq"], 0)
        self.assertEqual(state["data"], {"goal": "old"})

    def test_cli_output_keeps_utf8(self):
        self.cp.init()
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        result = subprocess.run(
            [sys.executable, str(TOOL), str(self.dir), "commit", "--json", '{"goal": "цель"}'],
            capture_output=True, text=True, encoding="utf-8", env=env,
        )
        self.assertIn("цель", result.stdout)

    def test_cli_bad_json_exit_1(self):
        self.cp.init()
        result = subprocess.run(
            [sys.executable, str(TOOL), str(self.dir), "commit", "--json", "{bad"],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 1)


if __name__ == "__main__":
    unittest.main()
