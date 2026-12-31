"""One read-only Codex CLI turn using the installed ChatGPT session."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

from loop_worktree import _git_env
from tier_runner import kill_process_tree


MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
EFFORTS = frozenset(("none", "minimal", "low", "medium", "high", "xhigh"))
ROLES = frozenset(("research", "architecture", "review"))
MAX_PROMPT_BYTES = 64 * 1024
MAX_EVENT_BYTES = 8 * 1024 * 1024
AUTH = ("-c", 'model_provider="openai"', "-c", 'forced_login_method="chatgpt"')
PRIVATE_ENV = frozenset(("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "CODEX_AUTH_TOKEN",
                         "OPENAI_BASE_URL", "OPENAI_ORG_ID", "OPENAI_PROJECT_ID"))
USAGE_FIELDS = ("input_tokens", "output_tokens", "cached_input_tokens",
                "cache_write_input_tokens", "reasoning_output_tokens")


class WorkerError(RuntimeError):
    def __init__(self, code, *, uncertain=False):
        super().__init__(code)
        self.code = code
        self.uncertain = uncertain


def invoke(argv, cwd, timeout, prompt=b""):
    env = {key: value for key, value in _git_env().items() if key.upper() not in PRIVATE_ENV}
    process_group = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                     else {"start_new_session": True})
    # Private, temporary handles keep large prompts and child pipes from blocking wait().
    try:
        with (tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as stdout,
              tempfile.TemporaryFile() as stderr):
            stdin.write(prompt)
            stdin.seek(0)
            proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=stdin, stdout=stdout,
                                    stderr=stderr, shell=False, **process_group)
            try:
                code = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                kill_process_tree(proc)
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired as cleanup_error:
                    raise WorkerError("codex-timeout", uncertain=True) from cleanup_error
                raise WorkerError("codex-timeout", uncertain=True) from exc
            except KeyboardInterrupt:
                kill_process_tree(proc)
                raise
            stdout.seek(0)
            stderr.seek(0)
            return code, stdout.read(MAX_EVENT_BYTES + 1), stderr.read(MAX_EVENT_BYTES + 1)
    except FileNotFoundError as exc:
        raise WorkerError("codex-unavailable") from exc
    except OSError as exc:
        raise WorkerError("codex-local-io", uncertain=True) from exc


def preflight(cwd):
    executable = shutil.which("codex.exe" if os.name == "nt" else "codex")
    if not executable:
        raise WorkerError("codex-unavailable")
    code, stdout, _ = invoke([executable, "--version"], cwd, 10)
    version = re.fullmatch(rb"codex-cli ([0-9][0-9A-Za-z.+-]{0,63})", stdout.strip())
    if code or not version:
        raise WorkerError("codex-cli-version")
    code, stdout, stderr = invoke([executable, *AUTH, "login", "status"], cwd, 10)
    reports = [report.strip() for report in (stdout, stderr) if report.strip()]
    if code or reports != [b"Logged in using ChatGPT"]:
        raise WorkerError("codex-chatgpt-auth-required")
    if sys.platform == "win32":
        code, stdout, _ = invoke([executable, "-s", "read-only", "sandbox", "windows", "--",
                                  "git", "rev-parse", "--verify", "HEAD"], cwd, 10)
        if code or not re.fullmatch(rb"[0-9a-f]{40}", stdout.strip()):
            raise WorkerError("codex-sandbox-unavailable")
    return executable, version[1].decode("ascii")


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


def normalize(stdout):
    if len(stdout) > MAX_EVENT_BYTES:
        raise WorkerError("codex-output-limit")
    stage = None
    text = legacy_text = None
    try:
        for line in stdout.decode("utf-8").split("\n"):
            if not line.strip():
                continue
            event = json.loads(line, object_pairs_hook=unique_fields)
            kind = event["type"]
            if kind in ("error", "turn.failed"):
                raise WorkerError("codex-turn-failed")
            if (kind == "thread.started" and stage is None
                    and isinstance(event["thread_id"], str) and event["thread_id"]):
                stage = "thread"
            elif kind == "turn.started" and stage == "thread":
                stage = "turn"
            elif kind in ("item.started", "item.updated", "item.completed") and stage == "turn":
                item = event["item"]
                if not all(isinstance(item[key], str) and item[key] for key in ("id", "type")):
                    raise ValueError
                if kind == "item.completed" and item["type"] == "agent_message":
                    phase, message = item.get("phase"), item["text"]
                    if not isinstance(message, str) or phase not in (None, "commentary", "final_answer"):
                        raise ValueError
                    if phase == "final_answer":
                        if text is not None:
                            raise ValueError
                        text = message
                    elif phase is None:
                        if legacy_text is not None:
                            raise ValueError
                        legacy_text = message
            elif kind == "turn.completed" and stage == "turn":
                receipt = event
                stage = "complete"
            else:
                raise ValueError
        answer = text if text is not None else legacy_text
        if stage != "complete" or not isinstance(answer, str) or not answer.strip():
            raise ValueError
        tokens = receipt["usage"]
        usage = {key: tokens[key] for key in USAGE_FIELDS if key in tokens}
        if (not {"input_tokens", "output_tokens"} <= usage.keys()
                or any(type(count) is not int or count < 0 for count in usage.values())):
            raise ValueError
        model = receipt.get("model")
        effort = receipt.get("reasoning_effort")
        if (model is not None and not MODEL.fullmatch(model)
                or effort is not None and effort not in EFFORTS):
            raise ValueError
        metadata = dict(usage=usage, reported_model=model, reported_effort=effort)
        return answer.strip().encode("utf-8") + b"\n", metadata
    except (AttributeError, KeyError, RecursionError, TypeError, ValueError) as exc:
        raise WorkerError("codex-jsonl-schema") from exc


def run(executable, cwd, model, effort, prompt, timeout):
    argv = [executable, *AUTH, "-a", "never", "exec", "--json", "--ephemeral",
            "--ignore-user-config", "--no-read-memories", "--no-subagents",
            "--disable", "multi_agent_v2", "--disable", "hooks", "--disable", "apps",
            "--disable", "plugins", "--disable", "skill_mcp_dependency_install",
            "-c", 'shell_environment_policy.inherit="core"',
            "--web-search", "disabled", "--sandbox", "read-only", "--model", model,
            "--effort", effort, "-C", str(cwd), "-"]
    started = time.monotonic()
    code, stdout, stderr = invoke(argv, cwd, timeout, prompt)
    if max(len(stdout), len(stderr)) > MAX_EVENT_BYTES:
        raise WorkerError("codex-output-limit")
    if code:
        error = stderr.lower()
        if any(fragment in error for fragment in (b"not logged in", b"401 unauthorized")):
            raise WorkerError("codex-chatgpt-auth-required")
        if code == 2 and b"unexpected argument" in error:
            raise WorkerError("codex-cli-incompatible")
        raise WorkerError("codex-exit", uncertain=code < 0 or code >= 0x80000000)
    answer, metadata = normalize(stdout)
    return answer, dict(metadata, elapsed_ms=round((time.monotonic() - started) * 1000))
