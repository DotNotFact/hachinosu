import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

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


class DurabilityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "state"

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(TOOL), str(self.dir), *args],
            capture_output=True, text=True, encoding="utf-8",
        )

    def test_default_is_sync_and_persists_with_fsync(self):
        cp = checkpoint.Checkpoint(self.dir)
        self.assertEqual(cp.durability, "sync")
        cp.init()
        original_fsync = os.fsync
        with mock.patch.object(checkpoint.os, "fsync", side_effect=original_fsync) as fsync:
            state = cp.commit({"goal": "sync"})
            self.assertGreaterEqual(fsync.call_count, 1)
        self.assertEqual(state["seq"], 1)
        self.assertEqual(checkpoint.Checkpoint(self.dir).load()["data"], {"goal": "sync"})

    def test_invalid_durability_rejected(self):
        for bad in ("fast", "", "SYNC", 1, True):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "sync"):
                    checkpoint.Checkpoint(self.dir, durability=bad)
        for mode in checkpoint.DURABILITY_MODES:
            self.assertEqual(checkpoint.Checkpoint(self.dir, durability=mode).durability, mode)

    def test_async_accepts_into_queue_and_flushes(self):
        cp = checkpoint.Checkpoint(self.dir, durability="async")
        cp.init()
        state = cp.commit({"goal": "async"})
        self.assertEqual(state["seq"], 1)
        self.assertEqual(cp.durability, "async")
        self.assertEqual(cp.flush(), 1)
        self.assertEqual(cp.load()["data"], {"goal": "async"})
        self.assertEqual(checkpoint.Checkpoint(self.dir).load()["seq"], 1)
        cp.close()

    def test_async_returns_before_background_write_finishes(self):
        entered = threading.Event()
        release = threading.Event()
        original = checkpoint.Checkpoint._apply_batch

        def slow_apply(self_checkpoint, items):
            entered.set()
            release.wait(5)
            return original(self_checkpoint, items)

        with mock.patch.object(checkpoint.Checkpoint, "_apply_batch", new=slow_apply):
            cp = checkpoint.Checkpoint(self.dir, durability="async")
            cp.init()
            try:
                accepted = cp.commit({"goal": "bg"})
                self.assertTrue(entered.wait(2))
                self.assertEqual(accepted["seq"], 1)
                self.assertEqual(cp.load()["seq"], 0)
                self.assertTrue(cp.has_queued_writes())
            finally:
                release.set()
            self.assertEqual(cp.flush(), 1)
        cp.close()
        self.assertEqual(checkpoint.Checkpoint(self.dir).load()["data"], {"goal": "bg"})

    def test_async_preserves_order_of_multiple_operations(self):
        cp = checkpoint.Checkpoint(self.dir, durability="async")
        cp.init()
        cp.commit({"goal": "a"})
        cp.pending({"calls": [{"id": "c1"}]})
        cp.commit({"goal": "b"})
        self.assertEqual(cp.flush(), 3)
        cp.close()
        state = checkpoint.Checkpoint(self.dir).load()
        self.assertEqual(state["seq"], 2)
        self.assertEqual(state["data"], {"goal": "b"})
        self.assertEqual(checkpoint.Checkpoint(self.dir).open_pending(), [])

    def test_exit_accumulates_until_flush_or_close(self):
        cp = checkpoint.Checkpoint(self.dir, durability="exit")
        cp.init()
        original_fsync = os.fsync
        with mock.patch.object(checkpoint.os, "fsync", side_effect=original_fsync) as fsync:
            cp.commit({"goal": "exit"})
            cp.pending({"calls": [{"id": "c1"}]})
            fsync.assert_not_called()
        disk = checkpoint.Checkpoint(self.dir)
        self.assertEqual(disk.load()["seq"], 0)
        self.assertEqual(disk.open_pending(), [])
        self.assertEqual(cp.flush(), 2)
        disk = checkpoint.Checkpoint(self.dir)
        self.assertEqual(disk.load()["data"], {"goal": "exit"})
        self.assertEqual(disk.open_pending(), [{"calls": [{"id": "c1"}]}])
        cp.close()

    def test_async_worker_error_surfaces_on_flush(self):
        # сбой записи в фоновом writer не глотается: flush поднимает ошибку
        cp = checkpoint.Checkpoint(self.dir, durability="async")
        cp.init()

        def boom(self_cp, items):
            raise OSError("disk full")

        with mock.patch.object(checkpoint.Checkpoint, "_apply_batch", new=boom):
            cp.commit({"goal": "x"})
            with self.assertRaises(OSError):
                cp.flush()
        cp.close()
        self.assertEqual(checkpoint.Checkpoint(self.dir).load()["seq"], 0)

    def test_exit_context_manager_flushes_on_exit(self):
        with checkpoint.Checkpoint(self.dir, durability="exit") as cp:
            cp.init()
            cp.commit({"goal": "from-context"})
            self.assertEqual(checkpoint.Checkpoint(self.dir).load()["seq"], 0)
        self.assertEqual(checkpoint.Checkpoint(self.dir).load()["data"], {"goal": "from-context"})

    def test_cli_exit_durability_persists_before_process_exit(self):
        self.assertEqual(self.run_cli("init").returncode, 0)
        result = self.run_cli(
            "commit", "--durability", "exit", "--json", '{"goal": "cli-exit"}')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = checkpoint.Checkpoint(self.dir).load()
        self.assertEqual(state["data"], {"goal": "cli-exit"})


class ForkTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "root"
        self.first = Path(self.tmp.name) / "branch-1"
        self.second = Path(self.tmp.name) / "branch-2"

    def snapshot(self, directory):
        return {
            path.relative_to(directory).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
            for path in sorted(directory.rglob("*")) if path.is_file()
        }

    def test_fork_keeps_original_unchanged_and_builds_lineage(self):
        cp = checkpoint.Checkpoint(self.root)
        cp.init()
        cp.commit({"goal": "root", "history": ["h1"]})
        cp.pending({"calls": [{"id": "c1", "name": "read"}]})
        before = self.snapshot(self.root)
        root_state = cp.load()
        root_id = root_state["meta"]["session_id"]
        child_state = checkpoint.fork(self.root, self.first)
        self.assertEqual(self.snapshot(self.root), before)
        child_id = child_state["meta"]["session_id"]
        self.assertNotEqual(child_id, root_id)
        self.assertEqual(child_state["meta"]["parent_id"], root_id)
        self.assertEqual(child_state["meta"]["forked_from"], self.root.resolve().as_posix())
        self.assertEqual(child_state["meta"]["lineage"], [root_id, child_id])
        self.assertEqual(child_state["data"], root_state["data"])
        self.assertEqual(child_state["seq"], root_state["seq"])
        self.assertFalse((self.first / "state.tmp").exists())
        self.assertFalse((self.first / "journal.tmp").exists())
        child = checkpoint.Checkpoint(self.first)
        self.assertEqual(child.open_pending(), [{"calls": [{"id": "c1", "name": "read"}]}])
        self.assertEqual(child.journal_entries()[-1]["op"], "fork")

    def test_fork_of_fork_extends_lineage(self):
        root = checkpoint.Checkpoint(self.root)
        root_state = root.init()
        root_id = root_state["meta"]["session_id"]
        first_state = root.fork(self.first)
        first_id = first_state["meta"]["session_id"]
        second_state = checkpoint.fork(self.first, self.second)
        second_id = second_state["meta"]["session_id"]
        self.assertEqual(second_state["meta"]["parent_id"], first_id)
        self.assertEqual(second_state["meta"]["forked_from"], self.first.resolve().as_posix())
        self.assertEqual(second_state["meta"]["lineage"], [root_id, first_id, second_id])
        self.assertEqual(root.load()["meta"]["lineage"], [root_id])
        self.assertEqual(checkpoint.Checkpoint(self.first).load()["meta"]["lineage"],
                         [root_id, first_id])

    def test_fork_refuses_missing_source_existing_target_and_same_dir(self):
        missing = Path(self.tmp.name) / "missing"
        with self.assertRaises(FileNotFoundError):
            checkpoint.fork(missing, self.first)
        self.assertFalse(missing.exists())
        cp = checkpoint.Checkpoint(self.root)
        cp.init()
        cp.commit({"goal": "root"})
        checkpoint.fork(self.root, self.first)
        before = self.snapshot(self.first)
        with self.assertRaises(FileExistsError):
            checkpoint.fork(self.root, self.first)
        self.assertEqual(self.snapshot(self.first), before)
        with self.assertRaisesRegex(ValueError, "тот же каталог"):
            checkpoint.fork(self.root, self.root)

    def test_fork_refuses_instance_with_unsaved_writes_then_forks_after_flush(self):
        # Контракт fork() (docstring): ветка экземпляра отказывает при
        # in-memory очереди; durability="exit" копит записи детерминированно
        # (воркер только у "async"). Ветка пути форкает сохранённое состояние.
        cp = checkpoint.Checkpoint(self.root, durability="exit")
        cp.init()
        cp.pending({"calls": [{"id": "c1", "name": "read"}]})
        self.assertTrue(cp.has_queued_writes())
        with self.assertRaisesRegex(RuntimeError, "несохранённые"):
            cp.fork(self.first)
        cp.flush()
        self.assertFalse(cp.has_queued_writes())
        cp.fork(self.first)
        child = checkpoint.Checkpoint(self.first)
        self.assertEqual(child.load()["data"], cp.load()["data"])
        self.assertEqual(child.open_pending(),
                         [{"calls": [{"id": "c1", "name": "read"}]}])

    def test_fork_cli(self):
        cp = checkpoint.Checkpoint(self.root)
        cp.init()
        cp.commit({"goal": "root"})
        root_id = cp.load()["meta"]["session_id"]
        before = self.snapshot(self.root)
        result = subprocess.run(
            [sys.executable, "-X", "utf8", str(TOOL), str(self.root),
             "fork", "--to", str(self.first)],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = json.loads(result.stdout)
        self.assertEqual(state["meta"]["parent_id"], root_id)
        self.assertEqual(self.snapshot(self.root), before)


class ToolLoopResumeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "state"
        self.cp = checkpoint.Checkpoint(self.dir)
        self.cp.init()

    def ids(self, calls):
        return [call["id"] for call in calls]

    def test_continue_returns_only_unfinished_and_is_idempotent(self):
        self.cp.pending({"calls": [
            {"id": "c1", "name": "read"},
            {"id": "c2", "name": "grep"},
            {"id": "c3", "name": "edit"},
        ]})
        self.cp.complete_call("c2", {"matches": 3})
        journal_before = len(self.cp.journal_entries())
        first = self.cp.continue_pending()
        self.assertTrue(first["pending"])
        self.assertEqual(self.ids(first["remaining"]), ["c1", "c3"])
        self.assertEqual(first["completed"], ["c2"])
        self.assertEqual(first["skipped_completed"], 1)
        self.assertEqual(first["results"], {"c2": {"matches": 3}})
        second = self.cp.continue_pending()
        self.assertEqual(self.ids(second["remaining"]), ["c1", "c3"])
        self.assertEqual(second["completed"], ["c2"])
        self.assertEqual(len(second["remaining"]), 2)
        self.assertEqual(len(self.cp.journal_entries()), journal_before)
        self.cp.complete_call("c1", "done")
        third = self.cp.continue_pending()
        self.assertEqual(self.ids(third["remaining"]), ["c3"])
        self.assertEqual(third["completed"], ["c1", "c2"])
        self.cp.complete_call("c3")
        final = self.cp.continue_pending()
        self.assertFalse(final["pending"])
        self.assertEqual(final["remaining"], [])
        self.assertEqual(final["completed"], ["c1", "c2", "c3"])

    def test_pending_updates_deduplicate_ids_and_commit_clears(self):
        self.cp.pending({"calls": [
            {"id": "a", "name": "read"},
            {"id": "a", "name": "read"},
            {"id": "b", "name": "grep"},
        ]})
        first = self.cp.continue_pending()
        self.assertEqual(self.ids(first["remaining"]), ["a", "b"])
        self.cp.pending({"calls": [{"id": "a", "status": "done", "result": "ok"}]})
        second = self.cp.continue_pending()
        self.assertEqual(self.ids(second["remaining"]), ["b"])
        self.assertEqual(second["completed"], ["a"])
        self.assertEqual(second["results"], {"a": "ok"})
        self.cp.commit({"goal": "finished"})
        final = self.cp.continue_pending()
        self.assertFalse(final["pending"])
        self.assertEqual(final["remaining"], [])
        self.assertEqual(final["completed"], [])

    def test_continue_reads_committed_tool_loop_state(self):
        self.cp.commit({"calls": [
            {"id": "x", "name": "read"},
            {"id": "y", "name": "grep", "status": "done", "result": "r"},
        ]})
        result = self.cp.continue_pending()
        self.assertEqual(self.ids(result["remaining"]), ["x"])
        self.assertEqual(result["completed"], ["y"])

    def test_terminal_failure_statuses_complete_call(self):
        # error/failed/skipped/cancelled - терминальные: мёртвый вызов не ретраится
        self.cp.pending({"calls": [
            {"id": "c1", "name": "read"},
            {"id": "c2", "name": "grep", "status": "failed"},
            {"id": "c3", "name": "edit", "status": "skipped"},
            {"id": "c4", "name": "run", "status": "cancelled"},
            {"id": "c5", "name": "plan", "status": "error"},
        ]})
        result = self.cp.continue_pending()
        self.assertEqual(self.ids(result["remaining"]), ["c1"])
        self.assertEqual(sorted(result["completed"]), ["c2", "c3", "c4", "c5"])

    def test_wiki_contract_statuses_and_marker_match_code(self):
        # wiki\long-running.md (домашний канон) документирует контракт tool-loop
        # и compact_history; расхождение wiki и кода = агент по документации
        # ретраит мёртвый вызов. Публичный комплект поставляет свой wiki-документ
        # из templates/public/ - там секции нет, контракт к нему не применим.
        wiki = (Path(__file__).resolve().parents[1]
                / "wiki" / "long-running.md").read_text(encoding="utf-8")
        if "Resume незавершённого tool-loop" not in wiki:
            self.skipTest("wiki без канонической секции tool-loop (публичный комплект)")
        for status in sorted(checkpoint.COMPLETED_TOOL_STATUSES):
            self.assertIn(status, wiki, f"статус {status} не упомянут в wiki")
        self.assertIn(checkpoint.DEFAULT_HISTORY_MARKER, wiki)
        self.assertIn(f"keep_last={checkpoint.DEFAULT_HISTORY_KEEP_LAST}", wiki)

    def test_complete_call_validates_id(self):
        for bad in ("", "   ", None, 1):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.cp.complete_call(bad)

    def test_cli_pending_complete_continue(self):
        def run(*args):
            return subprocess.run(
                [sys.executable, "-X", "utf8", str(TOOL), str(self.dir), *args],
                capture_output=True, text=True, encoding="utf-8",
            )

        pending = run("pending", "--json",
                       '{"calls": [{"id": "c1", "name": "read"}, {"id": "c2", "name": "grep"}]}')
        self.assertEqual(pending.returncode, 0, pending.stdout + pending.stderr)
        done = run("complete", "--call-id", "c2", "--result", '{"ok": true}')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        resumed = run("continue")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        result = json.loads(resumed.stdout)
        self.assertEqual(self.ids(result["remaining"]), ["c1"])
        self.assertEqual(result["completed"], ["c2"])
        self.assertEqual(result["results"], {"c2": {"ok": True}})


class HistoryCompactionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "state"
        self.cp = checkpoint.Checkpoint(self.dir)
        self.cp.init()

    def test_compact_history_keeps_last_and_preserves_pending(self):
        history = [f"h{i}" for i in range(10)]
        self.cp.commit({"goal": "long", "history": history})
        self.cp.pending({"calls": [{"id": "call-1", "name": "read"}]})
        state = self.cp.compact_history(keep_last=3, marker="[omitted]")
        self.assertEqual(state["seq"], 2)
        self.assertEqual(state["data"]["goal"], "long")
        compacted = state["data"]["history"]
        self.assertEqual(len(compacted), 4)
        self.assertEqual(compacted[0], {"marker": "[omitted]", "dropped": 7})
        self.assertEqual(compacted[1:], ["h7", "h8", "h9"])
        self.assertEqual(self.cp.open_pending(), [{"calls": [{"id": "call-1", "name": "read"}]}])
        resumed = self.cp.continue_pending()
        self.assertEqual([call["id"] for call in resumed["remaining"]], ["call-1"])
        entries = self.cp.journal_entries()
        self.assertEqual(entries[-1]["op"], "compact")
        self.assertEqual(entries[-1]["data"]["history"], compacted)
        self.assertEqual(checkpoint.Checkpoint(self.dir).load()["data"]["history"], compacted)

    def test_compact_history_short_history_noop_and_zero_keep(self):
        self.cp.commit({"history": ["a", "b"]})
        unchanged = self.cp.compact_history(keep_last=5)
        self.assertEqual(unchanged["seq"], 1)
        self.assertEqual(unchanged["data"]["history"], ["a", "b"])
        compacted = self.cp.compact_history(keep_last=0, marker="[cut]")
        self.assertEqual(compacted["seq"], 2)
        self.assertEqual(compacted["data"]["history"], [{"marker": "[cut]", "dropped": 2}])

    def test_compact_history_validation(self):
        with self.assertRaises(ValueError):
            self.cp.compact_history(keep_last=1)
        self.cp.commit({"history": ["a"]})
        for bad in (-1, True, "2"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.cp.compact_history(keep_last=bad)
        with self.assertRaises(ValueError):
            self.cp.compact_history(keep_last=1, marker="")
        with self.assertRaises(ValueError):
            self.cp.compact_history(keep_last=1, key="")

    def test_compact_history_cli(self):
        self.cp.commit({"history": [f"h{i}" for i in range(5)]})
        self.cp.pending({"calls": [{"id": "call-1"}]})
        result = subprocess.run(
            [sys.executable, "-X", "utf8", str(TOOL), str(self.dir),
             "compact-history", "--keep-last", "2", "--marker", "[cut]"],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = json.loads(result.stdout)
        self.assertEqual(state["data"]["history"][0], {"marker": "[cut]", "dropped": 3})
        self.assertEqual(state["data"]["history"][1:], ["h3", "h4"])
        self.assertEqual(self.cp.open_pending(), [{"calls": [{"id": "call-1"}]}])


if __name__ == "__main__":
    unittest.main()
