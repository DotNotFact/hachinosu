import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import codex_worker as worker


def stream(*events):
    return "\n".join(json.dumps(event, ensure_ascii=False) for event in events).encode("utf-8")


THREAD = {"type": "thread.started", "thread_id": "synthetic-thread"}
START = {"type": "turn.started"}
MESSAGE = {"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": "synthetic",
                                               "phase": "final_answer"}}
DONE = {"type": "turn.completed", "usage": {"input_tokens": 9, "output_tokens": 2,
                                            "cached_input_tokens": 0}}


class WorkerTests(unittest.TestCase):
    def test_completed_turn_normalizes_final_message_and_usage(self):
        noise = dict(MESSAGE, item=dict(MESSAGE["item"], phase="commentary", text="discard"))
        reply = dict(MESSAGE, item=dict(MESSAGE["item"], text=" А\u2028Б "))
        answer, metadata = worker.normalize(stream(THREAD, START, noise, reply, DONE))
        self.assertEqual(answer, "А\u2028Б\n".encode("utf-8"))
        self.assertEqual(metadata, dict(usage=DONE["usage"], reported_model=None, reported_effort=None))

    def test_partial_turn_failure_and_incompatible_schema_are_distinct(self):
        for output, error in (
            (stream(THREAD, START, MESSAGE, {"type": "turn.failed"}), "codex-turn-failed"),
            (stream(THREAD, START, MESSAGE), "codex-jsonl-schema"),
            (stream(THREAD, START, DONE, MESSAGE), "codex-jsonl-schema"),
            (stream(THREAD, START, MESSAGE, dict(DONE, usage={"input_tokens": True, "output_tokens": 2})),
             "codex-jsonl-schema"),
            (b"private failure detail", "codex-jsonl-schema"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(worker.WorkerError, f"^{error}$"):
                worker.normalize(output)

    def test_ambiguous_or_malformed_events_are_schema_errors(self):
        duplicate = b'{"type":"turn.failed",' + json.dumps(DONE).encode("utf-8")[1:]
        excessive_nesting = b'{"nest":' + b"[" * 2000 + b"0" + b"]" * 2000 + b"}"
        for raw in (
            stream(THREAD, START, MESSAGE) + b"\n" + duplicate,
            stream(THREAD, START, MESSAGE, MESSAGE, DONE),
            stream(THREAD, START, {"type": "item.started"}, MESSAGE, DONE),
            stream(THREAD, START, {"type": "item.updated", "item": {"id": 4}}, MESSAGE, DONE),
            stream(THREAD, START) + b"\n" + excessive_nesting,
        ):
            with self.assertRaisesRegex(worker.WorkerError, "^codex-jsonl-schema$"):
                worker.normalize(raw)

    def test_preflight_distinguishes_unavailable_cli_version_and_auth(self):
        with patch.object(worker.shutil, "which", return_value=None):
            with self.assertRaisesRegex(worker.WorkerError, "^codex-unavailable$"):
                worker.preflight(Path.cwd())
        with patch.object(worker.shutil, "which", return_value="codex"), patch.object(worker, "invoke") as invoke:
            invoke.return_value = (0, b"other-cli 1.0\n", b"")
            with self.assertRaisesRegex(worker.WorkerError, "^codex-cli-version$"):
                worker.preflight(Path.cwd())
            version = (0, b"codex-cli 0.180.0-alpha.5.1\n", b"")
            invoke.side_effect = [version, (0, b"Logged in using an API key\n", b"")]
            with self.assertRaisesRegex(worker.WorkerError, "^codex-chatgpt-auth-required$"):
                worker.preflight(Path.cwd())
            invoke.side_effect = [version, (0, b"", b"Logged in using ChatGPT\n"),
                                  (0, b"1" * 40 + b"\n", b"")]
            self.assertEqual(worker.preflight(Path.cwd()), ("codex", "0.180.0-alpha.5.1"))

    def test_windows_preflight_refuses_unavailable_sandbox_before_dispatch(self):
        cwd = Path.cwd()
        version = (0, b"codex-cli 0.180.0\n", b"")
        auth = (0, b"Logged in using ChatGPT\n", b"")
        unavailable = (1, b"", b"private sandbox failure detail")
        with (patch.object(worker.sys, "platform", "win32"),
              patch.object(worker.shutil, "which", return_value="codex"),
              patch.object(worker, "invoke", side_effect=[version, auth, unavailable]) as invoke):
            with self.assertRaisesRegex(worker.WorkerError, "^codex-sandbox-unavailable$"):
                worker.preflight(cwd)
        self.assertEqual(invoke.call_args.args,
                         (["codex", "-s", "read-only", "sandbox", "windows", "--",
                           "git", "rev-parse", "--verify", "HEAD"], cwd, 10))

    def test_route_is_explicit_and_model_report_is_separate(self):
        done = dict(DONE, model="reported-model", reasoning_effort="medium")
        raw = stream(THREAD, START, MESSAGE, done)
        with patch.object(worker, "invoke", return_value=(0, raw, b"private stderr")) as invoke:
            _, result = worker.run("codex", Path.cwd(), "requested-model", "high", b"private prompt", 10)
        argv, cwd, timeout, prompt = invoke.call_args.args
        self.assertEqual(argv[argv.index("--model") + 1], "requested-model")
        self.assertEqual(argv[argv.index("--effort") + 1], "high")
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        self.assertEqual(argv[argv.index("-a") + 1], "never")
        self.assertEqual(argv[-1], "-")
        self.assertNotIn("private prompt", argv)
        self.assertEqual((cwd, timeout, prompt), (Path.cwd(), 10, b"private prompt"))
        self.assertEqual((result["reported_model"], result["reported_effort"]), ("reported-model", "medium"))

    def test_nonzero_process_cannot_pass_with_completed_jsonl(self):
        raw = stream(THREAD, START, MESSAGE, DONE)
        for code, stderr, error in (
            (1, b"private stderr", "codex-exit"),
            (1, b"401 Unauthorized", "codex-chatgpt-auth-required"),
            (2, b"error: unexpected argument '--effort' found", "codex-cli-incompatible"),
        ):
            with self.subTest(error=error), patch.object(worker, "invoke", return_value=(code, raw, stderr)):
                with self.assertRaisesRegex(worker.WorkerError, f"^{error}$"):
                    worker.run("codex", Path.cwd(), "requested-model", "high", b"prompt", 10)

    def test_oversize_stderr_cannot_pass(self):
        raw = stream(THREAD, START, MESSAGE, DONE)
        with (patch.object(worker, "MAX_EVENT_BYTES", len(raw)),
              patch.object(worker, "invoke", return_value=(0, raw, b"x" * (len(raw) + 1)))):
            with self.assertRaisesRegex(worker.WorkerError, "^codex-output-limit$"):
                worker.run("codex", Path.cwd(), "requested-model", "high", b"prompt", 10)

    def test_child_receives_prompt_via_stdin_without_api_key_overrides(self):
        probe = ("import os, sys; "
                 "sys.exit(any(key in os.environ for key in ('OPENAI_API_KEY', 'CODEX_API_KEY')) "
                 "or sys.stdin.buffer.read() != b'synthetic input')")
        env = dict(os.environ, OPENAI_API_KEY="synthetic", CODEX_API_KEY="synthetic")
        # Restoring a patch.dict on Windows loses empty entries in the native environment.
        with patch.object(os, "environ", env), patch.object(
            worker.subprocess, "Popen", wraps=worker.subprocess.Popen
        ) as popen:
            self.assertEqual(worker.invoke([sys.executable, "-B", "-c", probe], Path.cwd(), 5,
                                           b"synthetic input"), (0, b"", b""))
        self.assertIsNotNone(popen.call_args.kwargs.get("env"))


if __name__ == "__main__":
    unittest.main()
