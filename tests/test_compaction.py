import contextlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOL = Path(__file__).resolve().parents[1] / "tools" / "compaction.py"
spec = importlib.util.spec_from_file_location("compaction", TOOL)
compaction = importlib.util.module_from_spec(spec)
spec.loader.exec_module(compaction)


class CompactionTest(unittest.TestCase):
    def test_pending_call_survives_even_when_last_message_exceeds_budget(self):
        messages = [{"content": "done"}, {"tool_calls": ["a", "b"]},
                    {"tool_call_id": "b", "content": "x" * 1000}]
        self.assertFalse(compaction.is_pair_boundary(messages, len(messages)))
        self.assertEqual(compaction.choose_cut(messages, 0), 1)

    def test_parallel_structured_callbacks_can_finish_out_of_order(self):
        messages = [{"tool_calls": [{"id": "a"}, {"id": "b"}]},
                    {"tool_call_id": "b"}, {"tool_call_id": "a"}]
        self.assertFalse(compaction.is_pair_boundary(messages, 2))
        self.assertTrue(compaction.is_pair_boundary(messages, 3))
        self.assertEqual(compaction.choose_cut(messages, 0), 3)

    def test_missing_or_duplicate_call_ids_cannot_be_compacted(self):
        for calls in ([{}], ["a", "a"], [None], [""], "a"):
            with self.assertRaises(ValueError):
                compaction.choose_cut([{"tool_calls": calls}], 0)
        for result in ("missing", "", []):
            with self.assertRaises(ValueError):
                compaction.choose_cut([{"tool_call_id": result}], 0)
        self.assertFalse(compaction.is_pair_boundary([], -1))
        self.assertFalse(compaction.is_pair_boundary([], 1))
        self.assertTrue(compaction.is_pair_boundary([], 0))

    def test_threshold_reserve_wins_when_smaller(self):
        self.assertEqual(compaction.threshold(1000, 900), 100)

    def test_threshold_85_percent_wins(self):
        self.assertEqual(compaction.threshold(1000, 100), 850)

    def test_pair_boundary(self):
        messages = [
            {"content": "u"},
            {"tool_calls": ["t1"]},
            {"tool_call_id": "t1", "content": "r"},
            {"content": "a"},
        ]
        self.assertTrue(compaction.is_pair_boundary(messages, 0))
        self.assertTrue(compaction.is_pair_boundary(messages, 1))
        self.assertFalse(compaction.is_pair_boundary(messages, 2))
        self.assertTrue(compaction.is_pair_boundary(messages, 3))
        self.assertTrue(compaction.is_pair_boundary(messages, 4))

    def test_choose_cut_steps_back_from_pair(self):
        messages = [
            {"content": "x" * 400},
            {"tool_calls": ["t1"]},
            {"tool_call_id": "t1", "content": "y" * 200},
            {"content": "z" * 4},
        ]
        budget = compaction.estimate_tokens(str(messages[3])) + compaction.estimate_tokens(str(messages[2]))
        self.assertEqual(compaction.choose_cut(messages, budget), 1)

    def test_choose_cut_respects_budget(self):
        messages = [{"content": "x" * 400}] * 5
        self.assertEqual(compaction.choose_cut(messages, 250), 3)

    def test_render_checkpoint_fixed_order_and_empty(self):
        text = compaction.render_checkpoint({"Goal": "g", "Done": ["a", "b"]})
        lines = text.splitlines()
        self.assertEqual(lines[0], "## Goal")
        self.assertIn("g", lines)
        self.assertIn("## Pending asks", lines)
        self.assertIn("- (пусто)", lines)
        self.assertLess(text.index("## Goal"), text.index("## Done"))
        self.assertLess(text.index("## Done"), text.index("## Unverified"))

    def test_checkpoint_preserves_source_and_protected_files(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "AGENTS.md").write_text("canon", encoding="utf-8")
            (root / "CLAUDE.md").write_text("adapter", encoding="utf-8")
            source = root / "session.json"
            messages = [
                {"role": "user", "content": "old context"},
                {"role": "assistant", "tool_calls": [{"id": "call-1"}]},
                {"role": "tool", "tool_call_id": "call-1", "content": "secret output"},
                {"role": "assistant", "content": "new context"},
            ]
            source.write_text(json.dumps(messages), encoding="utf-8")
            original = source.read_bytes()
            output = root / "checkpoint"
            metadata = compaction.write_checkpoint(source, output, root, budget=20,
                                                   sections={"Goal": "g", "Unverified": "live host"})
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual((root / "AGENTS.md").read_text(encoding="utf-8"), "canon")
            self.assertTrue(compaction.verify_protected(root, metadata["protected"]))
            self.assertNotIn("secret output", (output / "tail.jsonl").read_text(encoding="utf-8"))
            normalized = compaction.normalize_messages(messages)
            self.assertTrue(compaction.is_pair_boundary(normalized, metadata["cut"]))
            self.assertEqual(metadata["source_sha256"], compaction.hashlib.sha256(original).hexdigest())

    def test_opencode_adapter_redacts_tool_output_and_keeps_pair(self):
        export = {"messages": [{"info": {"role": "assistant"}, "parts": [
            {"type": "text", "text": "hello"},
            {"type": "tool", "callID": "call-1", "tool": "read", "state": {"output": "secret"}},
        ]}]}
        messages = compaction.normalize_messages(export)
        self.assertNotIn("secret", json.dumps(messages))
        self.assertFalse(compaction.is_pair_boundary(messages, 2))
        self.assertTrue(compaction.is_pair_boundary(messages, 3))

    def test_opencode_flat_export_supports_v2_format(self):
        export = {"messages": [
            {"type": "system", "text": "system secret"},
            {"type": "user", "text": "user secret"},
            {"type": "assistant", "content": [
                {"type": "reasoning", "text": "hidden reasoning"},
                {"type": "text", "text": "assistant secret"},
                {"type": "tool", "id": "call-1", "name": "read",
                 "state": {"status": "completed", "content": [{"type": "text", "text": "tool secret"}]}},
                {"type": "tool", "id": "call-2", "name": "bash",
                 "state": {"status": "error", "error": "error secret"}},
            ]},
            {"type": "compaction", "summary": "summary secret"},
            {"type": "model-switched", "model": "x"},
            {"type": "idle", "outcome": "done"},
        ]}
        messages = compaction.normalize_messages(export)
        dumped = json.dumps(messages)
        for secret in ("system secret", "user secret", "assistant secret", "tool secret",
                        "error secret", "summary secret", "hidden reasoning"):
            self.assertNotIn(secret, dumped)
        self.assertEqual([m["role"] for m in messages],
                         ["system", "user", "assistant", "assistant", "tool", "assistant", "tool", "system"])
        self.assertEqual(messages[1]["content_chars"], len("user secret"))
        self.assertEqual(messages[3]["tool_calls"][0]["id"], "call-1")
        self.assertEqual(messages[4]["tool_call_id"], "call-1")
        self.assertEqual(messages[6]["tool_call_id"], "call-2")

    def test_opencode_flat_export_preserves_text_when_requested(self):
        export = [
            {"type": "user", "text": "hello"},
            {"type": "assistant", "content": [{"type": "tool", "id": "call-1", "name": "read",
                                                "state": {"status": "completed",
                                                          "content": [{"type": "text", "text": "result"}]}}]},
        ]
        messages = compaction.normalize_messages(export, include_text=True)
        self.assertEqual(messages[0]["content"], "hello")
        self.assertEqual(messages[2]["content"], "result")
        self.assertFalse(compaction.is_pair_boundary(messages, 2))
        self.assertTrue(compaction.is_pair_boundary(messages, 3))

    def test_opencode_flat_tool_without_id_is_rejected(self):
        with self.assertRaises(ValueError):
            compaction.normalize_messages({"messages": [
                {"type": "assistant", "content": [{"type": "tool", "name": "read"}]}]})

    def test_flat_checkpoint_preserves_source_and_pairs(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "AGENTS.md").write_text("canon", encoding="utf-8")
            (root / "CLAUDE.md").write_text("adapter", encoding="utf-8")
            source = root / "session.json"
            source.write_text(json.dumps({"messages": [
                {"type": "user", "text": "old secret"},
                {"type": "assistant", "content": [
                    {"type": "tool", "id": "call-1", "name": "read",
                     "state": {"status": "completed", "content": [{"type": "text", "text": "tool secret"}]}}]},
                {"type": "user", "text": "new secret"},
            ]}), encoding="utf-8")
            original = source.read_bytes()
            output = root / "checkpoint"
            metadata = compaction.write_checkpoint(source, output, root, budget=0)
            self.assertEqual(source.read_bytes(), original)
            self.assertTrue(compaction.verify_protected(root, metadata["protected"]))
            tail = (output / "tail.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("secret", tail)
            normalized = compaction.normalize_messages(json.loads(original.decode("utf-8")))
            self.assertTrue(compaction.is_pair_boundary(normalized, metadata["cut"]))

    def test_generic_messages_drop_unknown_fields_when_redacting(self):
        messages = compaction.normalize_messages([
            {"role": "user", "content": "secret prompt", "summary": "secret summary",
             "reasoning": "secret reasoning"},
            {"role": "assistant", "tool_calls": [
                {"id": "call-1", "type": "function",
                 "function": {"name": "read", "arguments": "secret args"}}]},
            {"role": "tool", "tool_call_id": "call-1", "content": "secret output"},
        ])
        dumped = json.dumps(messages)
        for secret in ("secret prompt", "secret summary", "secret reasoning", "secret args", "secret output"):
            self.assertNotIn(secret, dumped)
        calls = [row["tool_calls"][0] for row in messages if "tool_calls" in row]
        self.assertEqual(calls, [{"id": "call-1"}])
        self.assertFalse(compaction.is_pair_boundary(messages, 2))
        self.assertTrue(compaction.is_pair_boundary(messages, 3))
        full = compaction.normalize_messages([{"role": "user", "content": "hello"}], include_text=True)
        self.assertEqual(full[0]["content"], "hello")

    def test_hook_cli_reads_stdin_and_returns_summary(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "AGENTS.md").write_text("canon", encoding="utf-8")
            (root / "CLAUDE.md").write_text("adapter", encoding="utf-8")
            output = root / "state" / "checkpoints" / "opencode" / "run-1"
            payload = {"messages": [
                {"type": "user", "text": "secret prompt"},
                {"type": "assistant", "content": [
                    {"type": "tool", "id": "call-1", "name": "read",
                     "state": {"status": "completed", "content": [{"type": "text", "text": "secret tool"}]}}]},
            ]}
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(TOOL), "hook", "--root", str(root), "--input", "-",
                 "--output", str(output)],
                input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8",
                cwd=str(TOOL.parents[1]), check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            result = json.loads(proc.stdout)
            self.assertIn("## Hachinosu deterministic checkpoint", result["summary"])
            self.assertIn("state/checkpoints/opencode/run-1/checkpoint.md", result["summary"])
            self.assertIn("не проверено", result["summary"])
            self.assertEqual(result["metadata"]["normalized_messages"], 3)
            self.assertEqual(result["metadata"]["tail_messages"], 3 - result["metadata"]["cut"])
            self.assertNotIn("secret", (output / "tail.jsonl").read_text(encoding="utf-8"))
            self.assertTrue(compaction.verify_protected(root, result["metadata"]["protected"]))
            self.assertNotIn("secret", result["summary"])

    def test_hook_extracts_existing_paths_and_redacts_text(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "AGENTS.md").write_text("canon", encoding="utf-8")
            (root / "CLAUDE.md").write_text("adapter", encoding="utf-8")
            (root / "tools").mkdir()
            (root / "tools" / "sample.py").write_text("x = 1\n", encoding="utf-8")
            output = root / "checkpoint"
            payload = {"messages": [
                {"type": "user", "text": "Посмотри tools/sample.py и AGENTS.md, игнорируй missing/nope.md. SECRET_TOKEN"},
                {"type": "assistant", "content": [{"type": "text", "text": "Проверено в tools/sample.py"}]},
            ]}
            metadata = compaction.write_checkpoint_bytes(
                json.dumps(payload).encode("utf-8"), output, root, budget=0)
            markdown = (output / "checkpoint.md").read_text(encoding="utf-8")
            tail = (output / "tail.jsonl").read_text(encoding="utf-8")
        self.assertEqual(metadata["extracted_identifiers"], 2)
        self.assertIn("- AGENTS.md", markdown)
        self.assertIn("- tools/sample.py", markdown)
        self.assertNotIn("missing/nope.md", markdown)
        self.assertNotIn("SECRET_TOKEN", markdown)
        self.assertNotIn("SECRET_TOKEN", tail)
        self.assertNotIn("missing/nope.md", tail)

    def test_edit_tool_results_threshold_keep_placeholder(self):
        messages = [
            {"role": "assistant", "tool_calls": [{"id": "a"}]},
            {"role": "tool", "tool_call_id": "a", "content": "first"},
            {"role": "assistant", "tool_calls": [{"id": "b"}]},
            {"role": "tool", "tool_call_id": "b", "content": "second"},
        ]
        self.assertEqual(compaction.edit_tool_results(messages, 10**6, 1), messages)
        edited = compaction.edit_tool_results(messages, 0, 1)
        self.assertEqual(edited[1]["content"], "[tool output omitted]")
        self.assertEqual(edited[1]["content_chars"], len("first"))
        self.assertEqual(edited[3]["content"], "second")
        self.assertTrue(compaction.is_pair_boundary(edited, 4))
        with self.assertRaises(ValueError):
            compaction.edit_tool_results(messages, -1, 1)

    def test_checkpoint_bytes_applies_context_editing(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "AGENTS.md").write_text("canon", encoding="utf-8")
            (root / "CLAUDE.md").write_text("adapter", encoding="utf-8")
            payload = {"messages": [
                {"type": "assistant", "content": [
                    {"type": "tool", "id": "a", "name": "read",
                     "state": {"status": "completed", "content": [{"type": "text", "text": "first output"}]}}]},
                {"type": "assistant", "content": [
                    {"type": "tool", "id": "b", "name": "read",
                     "state": {"status": "completed", "content": [{"type": "text", "text": "second output"}]}}]},
            ]}
            output = root / "cp"
            metadata = compaction.write_checkpoint_bytes(
                json.dumps(payload).encode("utf-8"), output, root, budget=2000,
                include_text=True, edit_trigger=0, edit_keep=1)
            tail = [json.loads(line) for line in
                    (output / "tail.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        contents = [row.get("content") for row in tail if row.get("role") == "tool"]
        self.assertEqual(contents, ["[tool output omitted]", "second output"])
        self.assertEqual(metadata["cut"], 0)

    def test_protected_change_is_detected(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "AGENTS.md").write_text("before", encoding="utf-8")
            (root / "CLAUDE.md").write_text("adapter", encoding="utf-8")
            snapshots = compaction.snapshot_protected(root, ["AGENTS.md"])
            (root / "AGENTS.md").write_text("after", encoding="utf-8")
            with self.assertRaises(ValueError):
                compaction.verify_protected(root, snapshots)

    def test_default_protected_allows_only_agents_md(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "AGENTS.md").write_text("canon", encoding="utf-8")
            source = root / "session.json"
            source.write_text(json.dumps({"messages": [{"type": "user", "text": "hi"}]}),
                               encoding="utf-8")
            metadata = compaction.write_checkpoint(source, root / "out", root, budget=0)
            self.assertEqual([row["path"] for row in metadata["protected"]], ["AGENTS.md"])
            direct = compaction.build_checkpoint(
                [{"role": "user", "content": "hi"}], {}, root)
            self.assertEqual([row["path"] for row in direct["protected"]], ["AGENTS.md"])

    def test_explicit_protected_paths_outside_root_are_rejected(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "AGENTS.md").write_text("canon", encoding="utf-8")
            for name in ("/AGENTS.md", "\\AGENTS.md", "C:AGENTS.md", "C:/AGENTS.md",
                          "../AGENTS.md"):
                with self.subTest(name=name):
                    with self.assertRaises(ValueError):
                        compaction.snapshot_protected(root, [name])

    def test_cli_rejects_escaping_protected_paths(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "AGENTS.md").write_text("canon", encoding="utf-8")
            source = root / "session.json"
            source.write_text(json.dumps({"messages": [{"type": "user", "text": "hi"}]}),
                               encoding="utf-8")
            for index, name in enumerate(("/AGENTS.md", "C:AGENTS.md")):
                with self.subTest(name=name):
                    output = root / f"out-{index}"
                    proc = subprocess.run(
                        [sys.executable, "-X", "utf8", "-B", str(TOOL), "checkpoint",
                         str(source), str(output), "--root", str(root), "--protect", name],
                        capture_output=True, text=True, encoding="utf-8",
                        cwd=str(TOOL.parents[1]), check=False)
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertIn("compaction failed: ValueError", proc.stderr)
                    self.assertNotIn("Traceback", proc.stderr)
                    self.assertFalse(output.exists())

    def test_protected_file_over_limit_rejected_by_stat_before_read(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            big = root / "BIG.md"
            with big.open("wb") as handle:
                handle.truncate(compaction.MAX_PROTECTED_BYTES + 1)
            with mock.patch.object(Path, "open", side_effect=AssertionError("read before stat")), \
                    mock.patch.object(Path, "read_bytes", side_effect=AssertionError("read before stat")):
                with self.assertRaises(ValueError) as caught:
                    compaction.snapshot_protected(root, ["BIG.md"])
            self.assertIn("too large", str(caught.exception))

    def test_input_file_over_limit_rejected_by_stat_before_read(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            big = root / "big.json"
            with big.open("wb") as handle:
                handle.truncate(compaction.MAX_INPUT_BYTES + 1)
            with mock.patch.object(Path, "open", side_effect=AssertionError("read before stat")):
                with self.assertRaises(ValueError) as caught:
                    compaction.read_input_file(big)
            self.assertIn("too large", str(caught.exception))

    def test_hook_rejects_stdin_over_limit(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "AGENTS.md").write_text("canon", encoding="utf-8")
            output = root / "out"
            proc = subprocess.Popen(
                [sys.executable, "-X", "utf8", "-B", str(TOOL), "hook", "--root", str(root),
                 "--input", "-", "--output", str(output)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=str(TOOL.parents[1]))
            remaining = compaction.MAX_INPUT_BYTES + 1
            with contextlib.suppress(BrokenPipeError, OSError):
                while remaining > 0:
                    piece = b"x" * min(1_000_000, remaining)
                    proc.stdin.write(piece)
                    remaining -= len(piece)
                proc.stdin.flush()
            with contextlib.suppress(OSError):
                proc.stdin.close()
            stdout, stderr = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 2, stderr.decode("utf-8", "replace"))
            text = stderr.decode("utf-8", "replace")
            self.assertIn("compaction failed: ValueError", text)
            self.assertNotIn("Traceback", text)
            self.assertEqual(stdout, b"")
            self.assertFalse(output.exists())

    def test_cli_budget_and_sections_errors(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "AGENTS.md").write_text("canon", encoding="utf-8")
            source = root / "session.json"
            source.write_text(json.dumps({"messages": [{"type": "user", "text": "hi"}]}),
                               encoding="utf-8")
            bad_sections = root / "sections.json"
            bad_sections.write_text("{not json", encoding="utf-8")
            cases = [
                (["--budget", "-1"], "compaction failed: ValueError"),
                (["--budget", "abc"], None),
                (["--sections", str(bad_sections)], "compaction failed: JSONDecodeError"),
            ]
            for index, (extra, expected) in enumerate(cases):
                with self.subTest(extra=extra):
                    output = root / f"out-{index}"
                    proc = subprocess.run(
                        [sys.executable, "-X", "utf8", "-B", str(TOOL), "checkpoint",
                         str(source), str(output), "--root", str(root), *extra],
                        capture_output=True, text=True, encoding="utf-8",
                        cwd=str(TOOL.parents[1]), check=False)
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertNotIn("Traceback", proc.stderr)
                    if expected:
                        self.assertIn(expected, proc.stderr)
                    self.assertFalse(output.exists())

    def test_resolve_context_tokens_usage_anchor_and_fallbacks(self):
        self.assertEqual(compaction.usage_tokens({"input_tokens": 100, "output_tokens": 20}), 120)
        self.assertEqual(compaction.usage_tokens({"prompt_tokens": 100, "completion_tokens": 5}), 105)
        self.assertEqual(compaction.usage_tokens({"total_tokens": 300}), 300)
        self.assertEqual(compaction.usage_tokens({"tokens": {"input": 10, "output": 2}}), 12)
        self.assertIsNone(compaction.usage_tokens({"input_tokens": True}))
        self.assertIsNone(compaction.usage_tokens("bad"))
        messages = [
            {"role": "user", "content": "alpha"},
            {"role": "assistant", "content": "beta"},
            {"role": "user", "content": "gamma"},
        ]
        anchor = {"tokens": 500, "messages": 2, "captured_at": "2026-12-25T00:00:00Z"}
        resolved = compaction.resolve_context_tokens(messages, anchor,
                                                     now="2026-12-25T00:00:00Z")
        self.assertEqual(resolved["source"], "usage")
        self.assertEqual(resolved["tokens"],
                         500 + compaction.estimate_tokens(str(messages[2])))
        self.assertEqual(resolved["anchor"]["messages"], 2)
        self.assertEqual(len(resolved["anchor"]["prefix_sha256"]), 64)
        self.assertIsNone(resolved["stale_reason"])
        estimate = compaction.estimate_messages_tokens(messages)
        missing = compaction.resolve_context_tokens(messages)
        self.assertEqual(missing["source"], "estimate")
        self.assertEqual(missing["tokens"], estimate)
        self.assertEqual(missing["tokens_estimate"], estimate)
        self.assertEqual(missing["stale_reason"], "missing")
        self.assertIsNone(missing["anchor"])
        changed = [dict(messages[0], content="changed"), messages[1], messages[2]]
        stale = compaction.resolve_context_tokens(changed, resolved["anchor"])
        self.assertEqual(stale["source"], "estimate")
        self.assertEqual(stale["tokens"], compaction.estimate_messages_tokens(changed))
        self.assertEqual(stale["stale_reason"], "prefix")
        self.assertIsNone(stale["anchor"])
        short = compaction.resolve_context_tokens(messages[:1], resolved["anchor"])
        self.assertEqual(short["source"], "estimate")
        self.assertEqual(short["stale_reason"], "message_count")
        expired = compaction.resolve_context_tokens(
            messages, resolved["anchor"], max_age_s=60, now="2026-12-25T01:00:00Z")
        self.assertEqual(expired["source"], "estimate")
        self.assertEqual(expired["stale_reason"], "expired")
        with self.assertRaises(ValueError):
            compaction.resolve_context_tokens(messages, anchor, max_age_s=-1)
        with self.assertRaises(ValueError):
            compaction.normalize_usage_anchor({"input_tokens": 0})
        with self.assertRaises(ValueError):
            compaction.normalize_usage_anchor(True)

    def test_soft_threshold_uses_usage_anchor_and_placeholder(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "AGENTS.md").write_text("canon", encoding="utf-8")
            payload = {"messages": [
                {"type": "assistant", "content": [
                    {"type": "tool", "id": "a", "name": "read",
                     "state": {"status": "completed",
                               "content": [{"type": "text", "text": "first output"}]}}]},
                {"type": "assistant", "content": [
                    {"type": "tool", "id": "b", "name": "read",
                     "state": {"status": "completed",
                               "content": [{"type": "text", "text": "second output"}]}}]},
            ]}
            normalized = compaction.normalize_messages(payload, include_text=True)
            metadata = compaction.write_checkpoint_bytes(
                json.dumps(payload).encode("utf-8"), root / "cp", root, budget=2000,
                include_text=True, soft_threshold=100, edit_keep=1,
                usage_anchor={"tokens": 5000, "messages": len(normalized)})
            tail = [json.loads(line) for line in
                    (root / "cp" / "tail.jsonl").read_text(encoding="utf-8").splitlines()
                    if line.strip()]
            contents = [row.get("content") for row in tail if row.get("role") == "tool"]
            self.assertEqual(contents, ["[tool output omitted]", "second output"])
            self.assertEqual(metadata["token_source"], "usage")
            self.assertEqual(metadata["tokens"], 5000)
            self.assertEqual(metadata["tokens_estimate"],
                             compaction.estimate_messages_tokens(normalized))
            self.assertEqual(metadata["soft_threshold"], 100)
            self.assertEqual(metadata["tool_results_edited"], 1)
            self.assertTrue(metadata["would_compact"])
            self.assertEqual(metadata["first_kept"], metadata["cut"])
            self.assertEqual(metadata["usage_anchor"]["messages"], len(normalized))
            untouched = compaction.write_checkpoint_bytes(
                json.dumps(payload).encode("utf-8"), root / "cp2", root, budget=2000,
                include_text=True, soft_threshold=10**6, edit_keep=1,
                usage_anchor={"tokens": 50, "messages": len(normalized)})
            self.assertEqual(untouched["tool_results_edited"], 0)
            self.assertEqual(untouched["token_source"], "usage")
            tail2 = [json.loads(line) for line in
                     (root / "cp2" / "tail.jsonl").read_text(encoding="utf-8").splitlines()
                     if line.strip()]
            self.assertEqual([row.get("content") for row in tail2 if row.get("role") == "tool"],
                             ["first output", "second output"])

    def test_hard_threshold_controls_compaction(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "AGENTS.md").write_text("canon", encoding="utf-8")
            payload = {"messages": [
                {"role": "user", "content": "old " * 50},
                {"role": "user", "content": "new " * 50},
            ]}
            below = compaction.write_checkpoint_bytes(
                json.dumps(payload).encode("utf-8"), root / "below", root, budget=0,
                include_text=True, hard_threshold=10**6,
                usage_anchor={"tokens": 100, "messages": 2})
            self.assertFalse(below["would_compact"])
            self.assertEqual(below["cut"], 0)
            self.assertEqual(below["tail_messages"], 2)
            self.assertEqual(below["token_source"], "usage")
            above = compaction.write_checkpoint_bytes(
                json.dumps(payload).encode("utf-8"), root / "above", root, budget=0,
                include_text=True, hard_threshold=100,
                usage_anchor={"tokens": 200, "messages": 2})
            self.assertTrue(above["would_compact"])
            self.assertEqual(above["cut"], 2)
            self.assertEqual(above["tail_messages"], 0)

    def test_first_kept_prevents_old_messages_returning(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "AGENTS.md").write_text("canon", encoding="utf-8")
            old = [
                {"role": "user", "content": "OLD-SECRET-1"},
                {"role": "user", "content": "OLD-SECRET-2"},
                {"role": "user", "content": "OLD-SECRET-3"},
            ]
            source = root / "session.json"
            source.write_text(json.dumps(old), encoding="utf-8")
            first = compaction.write_checkpoint(source, root / "cp1", root, budget=0,
                                                 include_text=True)
            self.assertEqual(first["first_kept"], 3)
            self.assertEqual(first["cut"], 3)
            second_messages = old + [{"role": "user", "content": "NEW-MESSAGE"}]
            source.write_text(json.dumps(second_messages), encoding="utf-8")
            second = compaction.write_checkpoint(
                source, root / "cp2", root, budget=10**6, include_text=True,
                resume=root / "cp1")
            self.assertEqual(second["first_kept"], 3)
            self.assertEqual(second["cut"], 3)
            self.assertEqual(second["tail_messages"], 1)
            tail = (root / "cp2" / "tail.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("OLD-SECRET", tail)
            self.assertIn("NEW-MESSAGE", tail)
            self.assertEqual(compaction.choose_cut(second_messages, 10**6, first_kept=2), 2)
            built = compaction.build_checkpoint(second_messages, {}, root, budget=10**6,
                                                 first_kept=2)
            self.assertEqual(built["first_kept"], 2)
            self.assertEqual(built["cut"], 2)
            self.assertNotIn("OLD-SECRET-1", json.dumps(built["tail"]))
            for invalid in (-1, True, 99):
                with self.subTest(invalid=invalid):
                    with self.assertRaises(ValueError):
                        compaction.choose_cut(second_messages, 0, first_kept=invalid)
            with self.assertRaises(ValueError):
                compaction.build_checkpoint(
                    [{"tool_calls": ["a"]}, {"tool_call_id": "a"}], {}, root,
                    budget=0, first_kept=1)

    def test_usage_anchor_survives_resume_with_new_messages(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "AGENTS.md").write_text("canon", encoding="utf-8")
            first_messages = [
                {"role": "user", "content": "one"},
                {"role": "assistant", "content": "two"},
            ]
            source = root / "session.json"
            source.write_text(json.dumps(first_messages), encoding="utf-8")
            first = compaction.write_checkpoint(
                source, root / "cp1", root, budget=2000,
                usage_anchor={"tokens": 1000, "messages": 2})
            self.assertEqual(first["token_source"], "usage")
            self.assertEqual(first["tokens"], 1000)
            self.assertIsNotNone(first["usage_anchor"])
            self.assertEqual(len(first["usage_anchor"]["prefix_sha256"]), 64)
            saved = json.loads(
                (root / "cp1" / "checkpoint.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["usage_anchor"], first["usage_anchor"])
            self.assertEqual(saved["token_source"], "usage")
            new_message = {"role": "user", "content": "three"}
            source.write_text(json.dumps(first_messages + [new_message]), encoding="utf-8")
            second = compaction.write_checkpoint(
                source, root / "cp2", root, budget=2000, resume=root / "cp1")
            self.assertEqual(second["token_source"], "usage")
            self.assertEqual(
                second["tokens"],
                1000 + compaction.estimate_tokens(str(new_message)))
            self.assertEqual(second["usage_anchor"]["messages"], 2)
            self.assertEqual(second["resumed_from"], (root / "cp1").as_posix())
            source.write_text(json.dumps([
                {"role": "user", "content": "rewritten"},
                first_messages[1],
                new_message,
            ]), encoding="utf-8")
            third = compaction.write_checkpoint(
                source, root / "cp3", root, budget=2000, resume=root / "cp1")
            self.assertEqual(third["token_source"], "estimate")
            self.assertEqual(third["usage_stale_reason"], "prefix")
            self.assertIsNone(third["usage_anchor"])

    def test_cli_soft_threshold_usage_anchor_and_resume(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "AGENTS.md").write_text("canon", encoding="utf-8")
            payload = {"messages": [
                {"type": "assistant", "content": [
                    {"type": "tool", "id": "a", "name": "read",
                     "state": {"status": "completed",
                               "content": [{"type": "text", "text": "first"}]}}]},
                {"type": "assistant", "content": [
                    {"type": "tool", "id": "b", "name": "read",
                     "state": {"status": "completed",
                               "content": [{"type": "text", "text": "second"}]}}]},
            ]}
            source = root / "session.json"
            source.write_text(json.dumps(payload), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(TOOL), "checkpoint",
                 str(source), str(root / "cp1"), "--root", str(root), "--include-text",
                 "--soft-threshold", "100", "--usage-anchor", "5000", "--edit-keep", "1"],
                capture_output=True, text=True, encoding="utf-8",
                cwd=str(TOOL.parents[1]), check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            first = json.loads(proc.stdout)
            self.assertEqual(first["token_source"], "usage")
            self.assertEqual(first["tokens"], 5000)
            self.assertEqual(first["tool_results_edited"], 1)
            self.assertEqual(first["soft_threshold"], 100)
            self.assertIsNone(first["hard_threshold"])
            self.assertIsNotNone(first["usage_anchor"])
            tail = [json.loads(line) for line in
                    (root / "cp1" / "tail.jsonl").read_text(encoding="utf-8").splitlines()
                    if line.strip()]
            self.assertEqual([row.get("content") for row in tail if row.get("role") == "tool"],
                             ["[tool output omitted]", "second"])
            proc2 = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(TOOL), "checkpoint",
                 str(source), str(root / "cp2"), "--root", str(root), "--include-text",
                 "--resume", str(root / "cp1"), "--budget", "0"],
                capture_output=True, text=True, encoding="utf-8",
                cwd=str(TOOL.parents[1]), check=False)
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            second = json.loads(proc2.stdout)
            self.assertEqual(second["token_source"], "usage")
            self.assertEqual(second["tokens"], 5000)
            self.assertEqual(second["first_kept"], 4)
            self.assertEqual(second["tail_messages"], 0)
            extended = {"messages": payload["messages"] + [
                {"type": "user", "text": "later message"}]}
            source.write_text(json.dumps(extended), encoding="utf-8")
            proc3 = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(TOOL), "checkpoint",
                 str(source), str(root / "cp3"), "--root", str(root), "--include-text",
                 "--resume", str(root / "cp2"), "--budget", "1000000"],
                capture_output=True, text=True, encoding="utf-8",
                cwd=str(TOOL.parents[1]), check=False)
            self.assertEqual(proc3.returncode, 0, proc3.stderr)
            third = json.loads(proc3.stdout)
            self.assertEqual(third["first_kept"], 4)
            self.assertEqual(third["cut"], 4)
            self.assertEqual(third["tail_messages"], 1)
            self.assertEqual(third["token_source"], "usage")
            self.assertEqual(
                third["tokens"],
                5000 + compaction.estimate_tokens(
                    str({"role": "user", "content": "later message"})))
            tail3 = (root / "cp3" / "tail.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("second", tail3)
            self.assertIn("later message", tail3)

    def test_edit_context_hook_cli(self):
        messages = [
            {"role": "assistant", "tool_calls": [{"id": "a"}]},
            {"role": "tool", "tool_call_id": "a", "content": "first output"},
            {"role": "assistant", "tool_calls": [{"id": "b"}]},
            {"role": "tool", "tool_call_id": "b", "content": "second output"},
        ]
        payload = {
            "messages": messages,
            "soft_threshold": 0,
            "keep": 1,
            "hard_threshold": 1000,
            "usage": {"input_tokens": 100, "output_tokens": 10},
        }
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", str(TOOL), "edit-context", "--json"],
            input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8",
            cwd=str(TOOL.parents[1]), check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["tokens"], 110)
        self.assertEqual(result["token_source"], "usage")
        self.assertEqual(result["tool_results_edited"], 1)
        self.assertFalse(result["would_compact"])
        self.assertEqual(result["action"], "edit")
        self.assertEqual(len(result["messages"]), 4)
        self.assertEqual([row.get("content") for row in result["messages"]
                          if row.get("role") == "tool"],
                         ["[tool output omitted]", "second output"])
        proc2 = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", str(TOOL), "edit-context",
             "--soft-threshold", "1000000", "--hard-threshold", "50"],
            input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8",
            cwd=str(TOOL.parents[1]), check=False)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        second = json.loads(proc2.stdout)
        self.assertEqual(second["tool_results_edited"], 0)
        self.assertTrue(second["would_compact"])
        self.assertEqual(second["action"], "compact")
        self.assertEqual(second["soft_threshold"], 1000000)
        self.assertEqual(second["hard_threshold"], 50)
        self.assertEqual(second["token_source"], "usage")
        plain = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", str(TOOL), "edit-context",
             "--soft-threshold", "1000000"],
            input=json.dumps({"messages": messages}), capture_output=True, text=True,
            encoding="utf-8", cwd=str(TOOL.parents[1]), check=False)
        self.assertEqual(plain.returncode, 0, plain.stderr)
        plain_result = json.loads(plain.stdout)
        self.assertEqual(plain_result["action"], "none")
        self.assertEqual(plain_result["token_source"], "estimate")
        self.assertEqual(plain_result["messages"], messages)
        bad = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", str(TOOL), "edit-context"],
            input="{broken", capture_output=True, text=True, encoding="utf-8",
            cwd=str(TOOL.parents[1]), check=False)
        self.assertEqual(bad.returncode, 2)
        self.assertEqual(bad.stdout, "")
        self.assertIn("compaction failed: JSONDecodeError", bad.stderr)
        self.assertNotIn("Traceback", bad.stderr)
        with self.assertRaises(ValueError):
            compaction.edit_context({"messages": messages}, first_kept=3)
        with self.assertRaises(ValueError):
            compaction.edit_context({"messages": messages}, soft_threshold=-1)

    def test_session_handoff_limits(self):
        for limit, warning in [(None, 400000), (1000000, 400000), (32000, 24000)]:
            self.assertFalse(compaction.handoff_status(warning - 1, limit)["handoff_due"])
            self.assertTrue(compaction.handoff_status(warning, limit)["handoff_due"])
        for count in (399999, 400000, 499999, 500000):
            result = compaction.edit_context(
                {"messages": [{"role": "user", "content": "тест"}]},
                usage_anchor={"tokens": count, "messages_count": 1},
                hard_threshold=900000,
            )
            self.assertEqual(result["handoff_due"], count >= 400000)
            self.assertEqual(result["would_compact"], count >= 500000)
            self.assertEqual(result["session_limit"], 500000)

    def test_budget_thresholds_and_cli_budgets(self):
        budgets = {
            "working_budget": 32768,
            "hard_cap": 65536,
            "output_reserve": 8192,
            "compact_at": 0.70,
        }
        expected = {"soft_threshold": 22937, "hard_threshold": 57344}
        self.assertEqual(compaction.budget_thresholds(budgets), expected)
        self.assertEqual(compaction.budget_thresholds({"budgets": budgets}), expected)
        invalid = [
            None,
            [],
            {"working_budget": 0},
            {"working_budget": 10, "hard_cap": 5, "output_reserve": 1, "compact_at": 0.5},
            {"working_budget": 10, "hard_cap": 20, "output_reserve": 10, "compact_at": 0.5},
            {"working_budget": 10, "hard_cap": 20, "output_reserve": 1, "compact_at": 1},
            {"working_budget": 10, "hard_cap": 20, "output_reserve": 1, "compact_at": True},
        ]
        for bad in invalid:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    compaction.budget_thresholds(bad)
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "AGENTS.md").write_text("canon", encoding="utf-8")
            source = root / "session.json"
            source.write_text(json.dumps([{"role": "user", "content": "hi"}]),
                               encoding="utf-8")
            budgets_file = root / "handoff.json"
            budgets_file.write_text(json.dumps({"budgets": budgets}), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(TOOL), "checkpoint",
                 str(source), str(root / "cp"), "--root", str(root),
                 "--budgets", str(budgets_file)],
                capture_output=True, text=True, encoding="utf-8",
                cwd=str(TOOL.parents[1]), check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            metadata = json.loads(proc.stdout)
            self.assertEqual(metadata["soft_threshold"], 22937)
            self.assertEqual(metadata["hard_threshold"], 57344)
            self.assertFalse(metadata["would_compact"])
            self.assertEqual(metadata["tool_results_edited"], 0)


if __name__ == "__main__":
    unittest.main()
