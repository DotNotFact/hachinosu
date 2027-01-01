import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import perpetual
import transcript_queue


class PerpetualTests(unittest.TestCase):
    def test_classify_missing(self):
        self.assertEqual(perpetual.classify_missing(r"knowledge\book\02-context.md"), "external")
        self.assertEqual(perpetual.classify_missing(r"tools\transforms"), "internal")

    def test_parse_backlog(self):
        rows = perpetual.parse_backlog("| 1 | A | todo | next step |\n| 2 | B | done | - |\n")
        self.assertEqual([(r["n"], r["status"]) for r in rows], [(1, "todo"), (2, "done")])

    def test_lane_backlog_checks_numbers_statuses_and_next(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "wiki").mkdir()
            (root / "wiki" / "backlog.md").write_text(
                "| # | Пункт | Статус | Следующий шаг |\n"
                "|---|---|---|---|\n"
                "| 1 | A | todo | short |\n"
                "| 2 | B | странный статус | enough words for next step |\n"
                "| 2 | C | done | - |\n"
                "| 4 | D | done | - |\n",
                encoding="utf-8")
            findings, gate = perpetual.lane_backlog(root)
        self.assertEqual(gate, "fail")
        messages = " ".join(f"{f['claim']} {f['evidence']}" for f in findings)
        self.assertIn("повторяются номера", messages)
        self.assertIn("пропущены номера", messages)
        self.assertIn("неизвестный статус", messages)
        self.assertIn("todo без следующего шага", messages)

    def test_lane_claims_reads_utf8_output_without_crashing(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "wiki").mkdir()
            for name in ("a.md", "b.md", "c.md"):
                (root / "wiki" / name).write_text("x", encoding="utf-8")
            (root / "tools").mkdir()
            (root / "tools" / "claims-check.py").write_text(
                "import sys\nprint('проверено 1 ссылок, нет: 1')\nprint('- wiki/missing.md')\nsys.exit(1)\n",
                encoding="utf-8")
            findings, gate = perpetual.lane_claims(0, root)
        self.assertEqual(gate, "fail")
        self.assertEqual(len(findings), 3)
        self.assertTrue(all("wiki/missing.md" in finding["claim"] for finding in findings))

    def test_validate_reviewer_rejects_praise_only(self):
        with self.assertRaises(ValueError):
            perpetual.validate_reviewer('{"verdict":"ok","findings":[]}')

    def test_validate_reviewer_accepts_strict(self):
        obj = perpetual.validate_reviewer(
            '{"verdict":"needs-proof","findings":[{"severity":"СУЩ","claim":"60 скиллов","evidence":"нет пересчёта"}]}')
        self.assertEqual(obj["findings"][0]["severity"], "СУЩ")

    def test_validate_reviewer_unwraps_prose(self):
        obj = perpetual.validate_reviewer(
            'Вот вердикт:\n```json\n{"verdict":"broken","findings":[{"severity":"КРИТ","claim":"x","evidence":"нет доказательства"}]}\n```')
        self.assertEqual(obj["verdict"], "broken")

    def test_actual_counts(self):
        c = perpetual.actual_counts()
        self.assertGreaterEqual(c["skills"], 60)
        self.assertEqual(c["rules"], 22)


class ConsoleTests(unittest.TestCase):
    def test_free_model_filter_is_free_only(self):
        text = "\n".join([
            "openrouter/z-ai/glm-5.3:free",
            "openrouter/acme/paid-model",
            "openrouter/prime-intellect/intellect-4:free",
            "basalt/qwen4-35b-a3b-free",
        ])
        self.assertEqual(perpetual.free_model_ids(text), [
            "basalt/qwen4-35b-a3b-free",
            "openrouter/prime-intellect/intellect-4:free",
            "openrouter/z-ai/glm-5.3:free",
        ])

    def test_opencode_agents_are_configured_not_live(self):
        rows = perpetual.parse_opencode_agents(json.dumps([
            {"id": "build", "name": "Build", "mode": "primary", "hidden": False},
            {"id": "explore", "name": "Explore", "mode": "subagent", "hidden": False},
        ]))
        self.assertEqual([row["name"] for row in rows], ["build", "explore"])
        self.assertEqual([row["role"] for row in rows], ["primary", "subagent"])
        self.assertTrue(all(row["status"] == "configured" and row["children"] is None for row in rows))

    def test_invalid_opencode_agents_catalog_is_rejected(self):
        with self.assertRaises(ValueError):
            perpetual.parse_opencode_agents("build (primary)\n")
        snapshot = perpetual.opencode_snapshot(lambda argv: {"ok": True, "text": "not json"})
        self.assertEqual(snapshot["status"], "unavailable")
        self.assertIn("invalid_agents", snapshot["error"])

    def test_models_snapshot_uses_single_catalog_and_filters_providers(self):
        calls = []
        catalog = "\n".join([
            "basalt/mistral5",
            "basalt/qwen4-35b-a3b",
            "opencode/deepseek-v4.1-flash-free",
            "openrouter/acme/paid-model",
            "openrouter/z-ai/glm-5.3:free",
        ])

        def runner(argv):
            calls.append(argv)
            return {"ok": True, "text": catalog}

        snapshot = perpetual.models_snapshot(runner)
        self.assertEqual(calls, [["opencode", "models"]])
        self.assertEqual(snapshot["openrouter"]["free_models"], ["openrouter/z-ai/glm-5.3:free"])
        self.assertEqual(snapshot["basalt"]["models"], ["basalt/mistral5", "basalt/qwen4-35b-a3b"])
        self.assertEqual(snapshot["openrouter"]["paid_calls"], 0)

    def test_command_json_preserves_orca_error(self):
        payload = json.dumps({"ok": False, "error": {"code": "runtime_unavailable"}})
        with mock.patch.object(perpetual, "_command_argv", side_effect=lambda argv: argv), \
                mock.patch.object(perpetual.subprocess, "run", return_value=mock.Mock(returncode=1, stdout=payload)):
            result = perpetual.command_json(["orca", "agent", "list", "--json"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "runtime_unavailable")

    def test_command_text_uses_utf8_with_replacement(self):
        with mock.patch.object(perpetual, "_command_argv", side_effect=lambda argv: argv), \
                mock.patch.object(perpetual.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="ok")) as run:
            result = perpetual.command_text(["opencode", "session", "list"])
        self.assertTrue(result["ok"])
        self.assertEqual(run.call_args.kwargs["encoding"], "utf-8")
        self.assertEqual(run.call_args.kwargs["errors"], "replace")

    def test_perpetual_snapshot_does_not_invent_usage(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "local").mkdir()
            (root / "state" / "tasks" / "perpetual").mkdir(parents=True)
            (root / "local" / "perpetual-heartbeat.json").write_text(json.dumps({
                "ts": perpetual.now_iso(), "state": "running", "round": 7, "lane": "reviewer", "pid": 123,
            }), encoding="utf-8")
            row = {"round": 7, "lane": "reviewer", "gate": "ok", "new_findings": 0,
                   "model": "local", "tokens_in": 0, "tokens_out": 0, "usage_known": False}
            (root / "state" / "tasks" / "perpetual" / "perpetual-rounds.jsonl").write_text(
                json.dumps(row) + "\n", encoding="utf-8")
            with mock.patch.object(perpetual, "pid_alive", return_value=True):
                snapshot = perpetual.perpetual_snapshot(root)
        self.assertTrue(snapshot["live"])
        self.assertIsNone(snapshot["last"]["tokens"])
        self.assertEqual(snapshot["last"]["findings"], 0)
        self.assertEqual(snapshot["queue"]["status"], "missing")
        self.assertEqual(snapshot["gate"]["status"], "missing")
        self.assertEqual(snapshot["checkpoints"]["status"], "missing")

    def test_perpetual_snapshot_marks_dead_or_stale_heartbeat(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "local").mkdir()
            (root / "state" / "tasks" / "perpetual").mkdir(parents=True)
            hb = root / "local" / "perpetual-heartbeat.json"
            hb.write_text(json.dumps({"ts": perpetual.now_iso(), "state": "running", "round": 1, "lane": "reviewer", "pid": 999999}), encoding="utf-8")
            with mock.patch.object(perpetual, "pid_alive", return_value=False):
                dead = perpetual.perpetual_snapshot(root)
            hb.write_text(json.dumps({"ts": "2020-01-01T00:00:00Z", "state": "running", "round": 1, "lane": "reviewer", "pid": 123}), encoding="utf-8")
            with mock.patch.object(perpetual, "pid_alive", return_value=True):
                stale = perpetual.perpetual_snapshot(root)
        self.assertEqual(dead["state"], "exited")
        self.assertFalse(dead["live"])
        self.assertFalse(dead["process_alive"])
        self.assertEqual(stale["state"], "stale")
        self.assertFalse(stale["live"])

    def test_lane_counts_detects_readme_mismatch_and_missing_line(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "VERSION").write_text("0.3.0", encoding="utf-8")
            (root / "CHANGELOG.md").write_text("## 0.3.0 · 2026-12-20\n", encoding="utf-8")
            counts = {"skills": 60, "evals": 60, "rules": 22, "wiki": 33, "agents": 15}
            readme = root / "README.md"
            readme.write_text("**Сейчас: 59 скиллов · 60 eval-наборов · 15 ролей агентов · 22 правила · 33 страницы wiki.**\n", encoding="utf-8")
            with mock.patch.object(perpetual, "actual_counts", return_value=counts):
                findings, gate = perpetual.lane_counts(root)
                self.assertEqual(gate, "fail")
                self.assertIn("README: счётчики не совпадают с ФС", findings[0]["claim"])
                readme.write_text("**Сейчас: 60 скиллов · 60 eval-наборов · 15 ролей агентов · 22 правила · 33 страницы wiki.**\n", encoding="utf-8")
                findings, gate = perpetual.lane_counts(root)
                self.assertEqual((findings, gate), ([], "ok"))
                readme.write_text("no counts here\n", encoding="utf-8")
                findings, gate = perpetual.lane_counts(root)
                self.assertEqual(gate, "fail")
                self.assertIn("не найдена строка счётчиков", findings[0]["claim"])

    def test_perpetual_snapshot_reads_queue_and_gate(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            state = root / "state" / "tasks" / "perpetual"
            state.mkdir(parents=True)
            rows = [
                {"id": "a", "status": "needs_review"},
                {"id": "b", "status": "done"},
                {"id": "c", "status": "blocked"},
                {"id": "d", "status": "needs_review"},
                {"id": "e", "status": "custom"},
            ]
            (state / "transcript-claims.jsonl").write_text(
                "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            (state / "task-gate.jsonl").write_text(
                json.dumps({"gate": "fail"}) + "\n" + json.dumps({"gate": "ok"}) + "\n", encoding="utf-8")
            checkpoint = root / "state" / "checkpoints" / "opencode" / "run-1"
            checkpoint.mkdir(parents=True)
            (checkpoint / "checkpoint.json").write_text(json.dumps({
                "created": "2026-12-25T11:00:00Z", "cut": 4, "tail_messages": 2,
            }), encoding="utf-8")
            snapshot = perpetual.perpetual_snapshot(root)
        self.assertEqual(snapshot["queue"], {
            "status": "present", "claims": 5, "needs_review": 2, "done": 1, "blocked": 1, "other": 1,
        })
        self.assertEqual(snapshot["gate"], {
            "status": "present", "records": 2, "ok": 1, "fail": 1, "last": "ok",
        })
        self.assertEqual(snapshot["checkpoints"], {
            "status": "present", "count": 1, "last": "run-1",
            "created": "2026-12-25T11:00:00Z", "cut": 4, "tail": 2,
        })

    def test_perpetual_snapshot_marks_invalid_queue_and_missing_gate(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            state = root / "state" / "tasks" / "perpetual"
            state.mkdir(parents=True)
            (state / "transcript-claims.jsonl").write_text("not json\n", encoding="utf-8")
            snapshot = perpetual.perpetual_snapshot(root)
        self.assertEqual(snapshot["queue"]["status"], "invalid")
        self.assertEqual(snapshot["queue"]["claims"], 0)
        self.assertEqual(snapshot["gate"]["status"], "missing")
        self.assertEqual(snapshot["gate"]["last"], "—")

    def test_render_shows_queue_and_gate_counts(self):
        snapshot = {
            "ts": "now",
            "perpetual": {
                "state": "running", "live": True, "round": 3, "lane": "claims", "rounds": 3,
                "last": {"gate": "ok", "findings": 1, "model": "tier0", "tokens": None},
                "queue": {"status": "present", "claims": 4, "needs_review": 2, "done": 1, "blocked": 1},
                "gate": {"status": "present", "records": 2, "ok": 1, "fail": 1, "last": "ok"},
                "checkpoints": {"status": "present", "count": 1, "last": "run-1",
                                "created": "now", "cut": 4, "tail": 2},
            },
            "orca": {"status": "unavailable", "agents": [], "workers": [], "worktrees": None, "error": ""},
            "opencode": {"status": "unavailable", "agents": [], "sessions": None, "live_subagents": None,
                         "error": ""},
            "models": {
                "openrouter": {"status": "unavailable", "free_only": True, "paid_calls": 0,
                               "free_models": [], "rate_limit": "unknown", "error": ""},
                "basalt": {"status": "unavailable", "models": [], "error": ""},
            },
            "registry": {"status": "present", "fetched_at": "2026-12-25T12:00:00Z",
                          "models_dev_models": 10817, "openrouter_free": 15,
                          "basalt_loaded": ["mistral5"]},
        }
        screen = perpetual.render(snapshot, width=120, unicode=False)
        self.assertIn("queue: present claims=4 needs_review=2 done=1 blocked=1", screen)
        self.assertIn("task gate: present records=2 ok=1 fail=1 last=ok", screen)
        self.assertIn("checkpoints: present count=1 cut=4 tail=2", screen)
        self.assertIn("registry: present models.dev=10817 openrouter_free=15 basalt_loaded=mistral5", screen)

    def test_render_catalog_shows_remaining_count(self):
        models = [f"openrouter/vendor/model-{i}:free" for i in range(10)]
        snapshot = {
            "ts": "now",
            "models": {
                "openrouter": {"status": "catalog", "free_only": True, "paid_calls": 0,
                               "free_models": models, "rate_limit": "unknown", "error": ""},
                "basalt": {"status": "catalog", "models": ["basalt/mistral5"], "error": ""},
            },
        }
        screen = perpetual.render(snapshot, width=70, unicode=False)
        self.assertIn("more)", screen)
        self.assertIn("Basalt: catalog models=basalt/mistral5", screen)

    def test_render_tolerates_invalid_width(self):
        snapshot = {"ts": "now"}
        self.assertIn("HACHINOSU", perpetual.render(snapshot, width=None, unicode=False))
        self.assertIn("HACHINOSU", perpetual.render(snapshot, width="bad", unicode=False))

    def test_render_marks_unknown_and_free_policy(self):
        snapshot = {
            "ts": "now",
            "perpetual": {"state": "stopped", "live": False, "round": 0, "lane": "—", "rounds": 0, "last": {}},
            "orca": {"status": "unavailable", "agents": [], "workers": [], "worktrees": None,
                     "error": "runtime_unavailable"},
            "opencode": {"status": "configured_only", "agents": [{"name": "build"}], "sessions": 2,
                         "live_subagents": None, "error": ""},
            "opencode_sessions": {"status": "available", "error": "", "sessions": [
                {"id": "ses_1", "parent": "", "directory": "D:\\hachinosu", "agent": "build",
                 "model": "mistral5", "provider": "basalt", "title": "Console task",
                 "outcome": "unknown", "updated": 0, "tokens": 123, "cost": 0},
                {"id": "ses_2", "parent": "ses_1", "directory": "D:\\other", "agent": "general",
                 "model": "qwen4-35b-a3b", "provider": "basalt", "title": "Subtask",
                 "outcome": "unknown", "updated": 0, "tokens": 10, "cost": 0},
            ]},
            "models": {
                "openrouter": {"status": "catalog", "free_only": True, "paid_calls": 0,
                               "free_models": ["openrouter/z-ai/glm-5.3:free"], "rate_limit": "unknown", "error": ""},
                "basalt": {"status": "unavailable", "models": [], "error": ""},
            },
        }
        screen = perpetual.render(snapshot, width=100, unicode=False)
        self.assertIn("READ-ONLY", screen)
        self.assertIn("subagents=?", screen)
        self.assertIn("live agents/subagents=unknown", screen)
        self.assertIn("OPEN CODE SESSIONS (ALL PROJECTS)", screen)
        self.assertIn("rows=2 dirs=2 live=unknown", screen)
        self.assertIn("D:\\hachinosu | build | mistral5 |", screen)
        self.assertIn("D:\\other | general(sub) | qwen4-35b-a3b |", screen)
        self.assertIn("FREE ONLY", screen)
        self.assertIn("glm-5.3:free", screen)
        self.assertIn("rate limit: unknown", screen)
        self.assertNotIn("\x1b", screen)

    def test_render_shows_session_cost_and_provider_warning(self):
        snapshot = {
            "ts": "now",
            "opencode_sessions": {"status": "available", "error": "", "sessions": [
                {"id": "ses_1", "parent": "", "directory": "D:\\hachinosu", "agent": "build",
                 "model": "subq-savant-1.5", "provider": "openrouter", "title": "Paid task",
                 "outcome": "unknown", "updated": 0, "tokens": 100, "cost": 1.98},
                {"id": "ses_2", "parent": "", "directory": "D:\\other", "agent": "build",
                 "model": "mistral5", "provider": "basalt", "title": "Local task",
                 "outcome": "unknown", "updated": 0, "tokens": 10, "cost": 0},
            ]},
        }
        screen = perpetual.render(snapshot, width=160, unicode=False)
        self.assertIn("cost: paid_sessions=1 total=$1.9800", screen)
        self.assertIn("warning: 1 sessions have non-zero cost (free-only policy)", screen)
        self.assertIn("provider=openrouter cost=$1.9800", screen)
        self.assertIn("provider=basalt", screen)

    def reviewer_reply(self, usage, finish="stop", content=None):
        if content is None:
            content = json.dumps({"verdict": "ok-with-proof", "findings": [
                {"severity": "МЕЛ", "claim": "line", "evidence": "path:1"}]})
        payload = {"choices": [{"finish_reason": finish, "message": {"content": content}}]}
        if usage is not None:
            payload["usage"] = usage
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "wiki").mkdir()
            (root / "wiki" / "a.md").write_text("review", encoding="utf-8")
            with mock.patch.object(perpetual, "ROOT", root), \
                    mock.patch.object(perpetual.http.client, "HTTPConnection") as conn:
                resp = conn.return_value.getresponse.return_value
                resp.status = 200
                resp.read.return_value = json.dumps(payload).encode()
                return perpetual.lane_reviewer(0, "local")

    def test_reviewer_usage_missing_partial_and_invalid_are_not_zero(self):
        for usage in (None, {}, {"prompt_tokens": 9}, {"completion_tokens": 3},
                      {"prompt_tokens": True, "completion_tokens": 1},
                      {"prompt_tokens": 1, "completion_tokens": -1},
                      {"prompt_tokens": "7", "completion_tokens": 1}):
            with self.subTest(usage=usage):
                _, gate, extra = self.reviewer_reply(usage)
                self.assertEqual(gate, "ok")
                self.assertIs(extra["usage_known"], False)
                self.assertIn(None, (extra["tokens_in"], extra["tokens_out"]))

    def test_reviewer_usage_explicit_zero_and_responses(self):
        for usage, pair in [
                ({"prompt_tokens": 0, "completion_tokens": 0}, (0, 0)),
                ({"input_tokens": 38, "output_tokens": 7,
                  "input_tokens_details": {"cached_tokens": 30}}, (38, 7))]:
            with self.subTest(usage=usage):
                _, gate, extra = self.reviewer_reply(usage)
                self.assertEqual(gate, "ok")
                self.assertTrue(extra["usage_known"])
                self.assertEqual((extra["tokens_in"], extra["tokens_out"]), pair)
                if "input_tokens_details" in usage:
                    self.assertEqual(extra["cache_read_tokens"], 30)

    def test_reviewer_usage_survives_interrupted_or_invalid_verdict(self):
        for reason in ("length", "stop"):
            with self.subTest(reason=reason):
                _, gate, extra = self.reviewer_reply(
                    {"prompt_tokens": 77, "completion_tokens": 25, "cost": 0.1},
                    finish=reason, content="incomplete")
                self.assertEqual(gate, "fail")
                self.assertTrue(extra["usage_known"])
                self.assertEqual((extra["tokens_in"], extra["tokens_out"]), (77, 25))
                self.assertEqual(extra["usd"], 0.1)
                control = mock.Mock()
                perpetual._loop_finish_round(control, {**extra, "gate": gate}, 1, "reviewer")
                self.assertEqual(control.record.call_args.kwargs["tokens"], 102)

    def test_usage_metrics_extracts_optional_counters(self):
        self.assertEqual(
            perpetual._usage_metrics({"prompt_tokens": 100, "completion_tokens": 10,
                                        "prompt_tokens_details": {"cached_tokens": 40},
                                        "cost": 0.125}),
            {"cache_read_tokens": 40, "cache_write_tokens": None, "usd": 0.125})
        self.assertEqual(
            perpetual._usage_metrics({"cache_read_tokens": 5, "cache_write_tokens": 2}),
            {"cache_read_tokens": 5, "cache_write_tokens": 2, "usd": None})
        self.assertEqual(
            perpetual._usage_metrics({"prompt_tokens_details": {"cached_tokens": -1},
                                        "cost": "free"}),
            {"cache_read_tokens": None, "cache_write_tokens": None, "usd": None})

    def test_parse_sessions_uses_location_agent_and_parent(self):
        rows = perpetual.parse_sessions(json.dumps({"data": [
            {"id": "ses_1", "parentID": "ses_0", "agent": "general",
             "model": {"id": "mistral5", "providerID": "basalt"},
             "location": {"directory": "D:\\work"}, "title": "Task", "outcome": None,
             "tokens": {"input": 10, "output": 2, "reasoning": 3},
             "time": {"updated": 2000}},
            {"id": "ses_2", "agent": "build", "model": {"id": "qwen4-35b-a3b", "providerID": "basalt"},
             "location": {"directory": "D:\\other"}, "title": "Other", "time": {"updated": 3000}},
        ]}))
        self.assertEqual([row["id"] for row in rows], ["ses_2", "ses_1"])
        self.assertEqual(rows[1]["directory"], "D:\\work")
        self.assertEqual(rows[1]["agent"], "general")
        self.assertEqual(rows[1]["model"], "mistral5")
        self.assertEqual(rows[1]["tokens"], 15)
        self.assertEqual(rows[1]["outcome"], "unknown")
        self.assertEqual(rows[1]["parent"], "ses_0")

    def test_global_sessions_snapshot_handles_unavailable_and_invalid(self):
        unavailable = perpetual.global_sessions_snapshot(lambda argv: {"ok": False, "error": "offline"})
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertEqual(unavailable["error"], "offline")
        invalid = perpetual.global_sessions_snapshot(lambda argv: {"ok": True, "text": "not json"})
        self.assertEqual(invalid["status"], "unavailable")
        self.assertEqual(invalid["error"], "invalid_json")

    def test_console_json_prints_snapshot(self):
        snapshot = {"ts": "now", "root": "D:\\hachinosu"}
        out = io.StringIO()
        with mock.patch.object(perpetual, "collect_snapshot", return_value=snapshot), redirect_stdout(out):
            code = perpetual.cmd_console(SimpleNamespace(json=True, once=False, width=100, refresh=10))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue()), snapshot)

    def test_queue_lane_waits_without_claim_contract(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            base = root / "inbox" / "transcribers" / "md"
            base.mkdir(parents=True)
            (base / "sample.md").write_text("`[00:01] claim one\n", encoding="utf-8")
            findings, gate = perpetual.lane_queue(root, seconds=30)
            queue = root / "state" / "tasks" / "perpetual" / "transcript-claims.jsonl"
            rows = transcript_queue.read_queue(queue)
            self.assertFalse((root / "state" / "tasks" / "perpetual" / "task-gate.jsonl").exists())
        self.assertEqual((findings, gate), ([], "ok"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "needs_review")

    def test_queue_lane_skips_uncontracted_claims(self):
        root, queue = self._queue_root(True)
        rows = transcript_queue.read_queue(queue)
        extra = {"id": "uncontracted", "source": "a.md", "line": 1, "timecode": "00:00",
                 "text": "claim without contract", "status": "needs_review", "tags": ["transcript"]}
        queue.write_text("".join(json.dumps(row) + "\n" for row in [extra] + rows), encoding="utf-8")
        findings, gate = perpetual.lane_queue(root, seconds=30)
        rows = {row["id"]: row for row in transcript_queue.read_queue(queue)}
        self.assertEqual((findings, gate), ([], "ok"))
        self.assertEqual(rows["uncontracted"]["status"], "needs_review")
        self.assertEqual([row["status"] for row in rows.values() if row["id"] != "uncontracted"], ["done"])

    def _queue_root(self, passing):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        root = Path(work.name)
        base = root / "inbox" / "transcribers" / "md"
        base.mkdir(parents=True)
        (base / "sample.md").write_text("`[00:01] claim one\n", encoding="utf-8")
        (root / "AGENTS.md").write_text("canon", encoding="utf-8")
        (root / "CLAUDE.md").write_text("adapter", encoding="utf-8")
        queue = root / "state" / "tasks" / "perpetual" / "transcript-claims.jsonl"
        transcript_queue.build_queue(root, queue)
        rows = transcript_queue.read_queue(queue)
        tests = root / "tests"
        tests.mkdir()
        test = tests / "test_smoke.py"
        test.write_text(
            "import unittest\nclass Smoke(unittest.TestCase):\n    def test_smoke(self):\n"
            + ("        self.assertTrue(True)\n" if passing else "        self.fail('expected')\n"),
            encoding="utf-8")
        relative = "tests/test_smoke.py"
        contract = {
            "id": "queue-smoke", "claim_id": rows[0]["id"], "title": "Smoke",
            "goal": "Run pinned test", "acceptance": "Gate records the result",
            "free_only": True, "files": [relative], "tests": [relative],
            "test_sha256": {relative: hashlib.sha256(test.read_bytes()).hexdigest()},
            "budget": {"seconds": 30, "tokens": 1000, "usd": 0},
        }
        (root / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
        rows[0]["contract"] = "contract.json"
        queue.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return root, queue

    def test_queue_lane_marks_done_only_after_gate(self):
        root, queue = self._queue_root(True)
        findings, gate = perpetual.lane_queue(root, seconds=30)
        self.assertEqual((findings, gate), ([], "ok"))
        self.assertEqual(transcript_queue.read_queue(queue)[0]["status"], "done")
        self.assertTrue((root / "state" / "tasks" / "perpetual" / "task-gate.jsonl").exists())

    def test_queue_lane_blocks_failed_contract(self):
        root, queue = self._queue_root(False)
        findings, gate = perpetual.lane_queue(root, seconds=30)
        self.assertEqual(gate, "fail")
        self.assertEqual(len(findings), 1)
        self.assertIn("не прошёл gate", findings[0]["claim"])
        self.assertEqual(transcript_queue.read_queue(queue)[0]["status"], "blocked")

    def test_collect_snapshot_uses_only_read_only_commands(self):
        calls = []

        def json_runner(argv):
            calls.append(argv)
            return {"ok": False, "error": "offline"}

        def text_runner(argv):
            calls.append(argv)
            return {"ok": False, "error": "offline"}

        with tempfile.TemporaryDirectory() as work:
            snapshot = perpetual.collect_snapshot(Path(work), json_runner, text_runner)
        self.assertEqual(calls, [
            ["orca", "worktree", "ps", "--json"],
            ["orca", "agent", "list", "--json"],
            ["orca", "orchestration", "worker-list", "--json"],
            ["opencode", "debug", "agents"],
            ["opencode", "api", "get", "/api/session"],
            ["opencode", "models"],
        ])
        self.assertEqual(snapshot["orca"]["status"], "unavailable")
        self.assertEqual(snapshot["opencode"]["status"], "unavailable")
        self.assertEqual(snapshot["opencode_sessions"]["status"], "unavailable")
        self.assertEqual(snapshot["models"]["openrouter"]["paid_calls"], 0)
        self.assertEqual(snapshot["registry"]["status"], "missing")


class ReviewFixesTests(unittest.TestCase):
    @staticmethod
    def _foreign_process():
        return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])

    @staticmethod
    def _cleanup_process(proc):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

    def _temp_paths(self, work):
        base = Path(work)
        local = base / "local"
        local.mkdir(parents=True, exist_ok=True)
        return {
            "base": base,
            "local": local,
            "ROUNDS": base / "state" / "tasks" / "perpetual" / "perpetual-rounds.jsonl",
            "HEARTBEAT": local / "perpetual-heartbeat.json",
            "PIDFILE": local / "perpetual.pid",
            "STOPFILE": local / "perpetual.stop",
            "DASHBOARD": local / "perpetual-quality.html",
        }

    def test_lane_claims_fails_on_nonzero_without_findings(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "wiki").mkdir()
            for name in ("a.md", "b.md", "c.md"):
                (root / "wiki" / name).write_text("x", encoding="utf-8")
            (root / "tools").mkdir()
            (root / "tools" / "claims-check.py").write_text(
                "import sys\nprint('проверено 1 ссылок, нет: 1')\nsys.exit(2)\n",
                encoding="utf-8")
            findings, gate = perpetual.lane_claims(0, root)
        self.assertEqual(gate, "fail")
        self.assertEqual(len(findings), 3)
        self.assertTrue(all(f["severity"] == "КРИТ" for f in findings))
        self.assertTrue(all("claims-check exit 2 без разбираемого вывода" in f["claim"] for f in findings))

    def test_lane_claims_missing_tool_fails_gate(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "wiki").mkdir()
            (root / "wiki" / "a.md").write_text("x", encoding="utf-8")
            findings, gate = perpetual.lane_claims(0, root)
        self.assertEqual(gate, "fail")
        self.assertTrue(findings)
        self.assertTrue(all(f["severity"] == "КРИТ" for f in findings))
        self.assertTrue(all("без разбираемого вывода" in f["claim"] for f in findings))

    def test_lane_claims_external_only_is_ok(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "wiki").mkdir()
            (root / "wiki" / "a.md").write_text("x", encoding="utf-8")
            (root / "tools").mkdir()
            (root / "tools" / "claims-check.py").write_text(
                "print('miss')\nprint('- knowledge\\\\book\\\\02-context.md')\nimport sys\nsys.exit(1)\n",
                encoding="utf-8")
            findings, gate = perpetual.lane_claims(0, root)
        self.assertEqual(gate, "ok")
        self.assertTrue(findings)
        self.assertTrue(all(f["severity"] == "МЕЛ" for f in findings))

    def test_lane_reviewer_empty_wiki_returns_crit(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "wiki").mkdir()
            with mock.patch.object(perpetual, "ROOT", root):
                findings, gate, extra = perpetual.lane_reviewer(0, "mistral5")
        self.assertEqual(gate, "fail")
        self.assertEqual(findings[0]["severity"], "КРИТ")
        self.assertIn("каталог wiki пуст", findings[0]["claim"])
        self.assertEqual(extra["model"], "mistral5")

    def test_lane_counts_missing_readme_and_version_returns_crit(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "skills").mkdir()
            findings, gate = perpetual.lane_counts(root)
        self.assertEqual(gate, "fail")
        claims = " ".join(f["claim"] for f in findings)
        self.assertIn("README", claims)
        self.assertIn("VERSION", claims)
        self.assertTrue(all(f["severity"] == "КРИТ" for f in findings))

    def test_run_one_catches_lane_exceptions_and_records_round(self):
        for exception in (OSError, ValueError, TypeError, KeyError, ZeroDivisionError):
            with self.subTest(exception=exception.__name__):
                appended = []
                out = io.StringIO()
                seen = Path(tempfile.mkdtemp()) / "findings-seen.json"
                self.addCleanup(shutil.rmtree, seen.parent, ignore_errors=True)
                with mock.patch.object(perpetual, "heartbeat"), \
                        mock.patch.object(perpetual, "append_round", side_effect=appended.append), \
                        mock.patch.object(perpetual, "render_dashboard") as dashboard, \
                        mock.patch.object(perpetual, "SEEN_FINDINGS", seen), \
                        mock.patch.object(perpetual, "lane_counts", side_effect=exception("boom")), \
                        redirect_stdout(out):
                    rec = perpetual.run_one(5, "counts", "auto")
                self.assertEqual(rec["gate"], "fail")
                self.assertEqual(rec["outcome"], "blocked")
                self.assertEqual(rec["findings"][0]["severity"], "КРИТ")
                self.assertIn(exception.__name__, rec["findings"][0]["claim"])
                self.assertEqual(appended, [rec])
                dashboard.assert_called_once_with()

    def test_cmd_run_stop_after_empty_uses_rounds_since_start(self):
        with tempfile.TemporaryDirectory() as work:
            paths = self._temp_paths(work)
            paths["ROUNDS"].parent.mkdir(parents=True, exist_ok=True)
            paths["ROUNDS"].write_text(json.dumps({
                "round": 100, "lane": "claims", "gate": "ok", "new_findings": 0,
                "elapsed_ms": 1, "model": "tier0", "tokens_in": 0, "tokens_out": 0,
            }) + "\n", encoding="utf-8")
            calls = []

            def fake_run_one(round_no, lane, model):
                calls.append((round_no, lane))
                return {"round": round_no, "lane": lane, "gate": "ok", "new_findings": 0,
                        "elapsed_ms": 0, "model": "tier0", "tokens_in": 0, "tokens_out": 0}

            args = SimpleNamespace(rounds=6, model="auto", delay=0, stop_after_empty=2)
            with mock.patch.object(perpetual, "ROUNDS", paths["ROUNDS"]), \
                    mock.patch.object(perpetual, "LOCAL", paths["local"]), \
                    mock.patch.object(perpetual, "HEARTBEAT", paths["HEARTBEAT"]), \
                    mock.patch.object(perpetual, "STOPFILE", paths["STOPFILE"]), \
                    mock.patch.object(perpetual, "DASHBOARD", paths["DASHBOARD"]), \
                    mock.patch.object(perpetual, "pick_model", return_value="mistral5"), \
                    mock.patch.object(perpetual, "run_one", side_effect=fake_run_one), \
                    redirect_stdout(io.StringIO()):
                code = perpetual.cmd_run(args)
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 6)
        self.assertEqual([round_no for round_no, _ in calls], list(range(101, 107)))
        self.assertEqual({lane for _, lane in calls}, set(perpetual.LANES))

    def test_cmd_run_rejects_negative_rounds_and_delay(self):
        cases = [
            SimpleNamespace(rounds=-1, model="auto", delay=0, stop_after_empty=2),
            SimpleNamespace(rounds=1, model="auto", delay=-0.5, stop_after_empty=2),
            SimpleNamespace(rounds=1, model="auto", delay=0, stop_after_empty=-1),
        ]
        for args in cases:
            with self.subTest(args=args):
                with mock.patch.object(perpetual, "pick_model") as pick, \
                        mock.patch.object(perpetual, "run_one") as run_one, \
                        redirect_stdout(io.StringIO()), \
                        mock.patch.object(sys, "stderr", new=io.StringIO()):
                    code = perpetual.cmd_run(args)
                self.assertEqual(code, 2)
                pick.assert_not_called()
                run_one.assert_not_called()

    def test_heartbeat_state_rejects_foreign_live_pid(self):
        proc = self._foreign_process()
        self.addCleanup(self._cleanup_process, proc)
        hb = {"ts": perpetual.now_iso(), "state": "running", "round": 1, "lane": "claims", "pid": proc.pid}
        self.assertFalse(perpetual.pid_alive(proc.pid))
        state, age, alive, live = perpetual.heartbeat_state(hb)
        self.assertEqual(state, "exited")
        self.assertFalse(alive)
        self.assertFalse(live)
        self.assertIsNotNone(age)

    def test_process_identity_requires_perpetual_command_line(self):
        hb = {"ts": perpetual.now_iso(), "state": "running", "round": 2, "lane": "claims", "pid": 424242}
        owned = r"C:\Python\python.exe D:\hachinosu\tools\perpetual.py run"
        foreign = r"C:\Python\python.exe -c import time"
        with mock.patch.object(perpetual, "_pid_exists", return_value=True), \
                mock.patch.object(perpetual, "process_command_line", return_value=owned):
            self.assertTrue(perpetual.pid_alive(424242))
            self.assertTrue(perpetual.heartbeat_state(hb)[3])
        with mock.patch.object(perpetual, "_pid_exists", return_value=True), \
                mock.patch.object(perpetual, "process_command_line", return_value=foreign):
            self.assertFalse(perpetual.pid_alive(424242))
            self.assertFalse(perpetual.heartbeat_state(hb)[3])

    def test_perpetual_snapshot_with_foreign_pid_is_not_live(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            local = root / "local"
            local.mkdir()
            (local / "perpetual-heartbeat.json").write_text(json.dumps({
                "ts": perpetual.now_iso(), "state": "running", "round": 3, "lane": "claims", "pid": 424242,
            }), encoding="utf-8")
            with mock.patch.object(perpetual, "_pid_exists", return_value=True), \
                    mock.patch.object(perpetual, "process_command_line",
                                      return_value=r"C:\Python\python.exe -c import time"):
                snapshot = perpetual.perpetual_snapshot(str(root))
        self.assertEqual(snapshot["state"], "exited")
        self.assertFalse(snapshot["live"])
        self.assertFalse(snapshot["process_alive"])

    def test_cmd_stop_does_not_kill_foreign_process(self):
        proc = self._foreign_process()
        self.addCleanup(self._cleanup_process, proc)
        with tempfile.TemporaryDirectory() as work:
            paths = self._temp_paths(work)
            paths["PIDFILE"].write_text(str(proc.pid), encoding="utf-8")
            out = io.StringIO()
            with mock.patch.object(perpetual, "PIDFILE", paths["PIDFILE"]), \
                    mock.patch.object(perpetual, "STOPFILE", paths["STOPFILE"]), \
                    mock.patch.object(perpetual, "LOCAL", paths["local"]), \
                    mock.patch.object(perpetual, "HEARTBEAT", paths["HEARTBEAT"]), \
                    mock.patch.object(perpetual, "ROUNDS", paths["ROUNDS"]), \
                    mock.patch.object(perpetual, "DASHBOARD", paths["DASHBOARD"]), \
                    redirect_stdout(out):
                code = perpetual.cmd_stop()
            self.assertEqual(code, 0)
            self.assertIsNone(proc.poll())
            self.assertIn("not a live perpetual process", out.getvalue())
            self.assertTrue(paths["STOPFILE"].exists())
            self.assertFalse(paths["PIDFILE"].exists())

    def test_cmd_stop_kills_verified_perpetual_process(self):
        with tempfile.TemporaryDirectory() as work:
            paths = self._temp_paths(work)
            paths["PIDFILE"].write_text("424242", encoding="utf-8")
            out = io.StringIO()
            with mock.patch.object(perpetual, "PIDFILE", paths["PIDFILE"]), \
                    mock.patch.object(perpetual, "STOPFILE", paths["STOPFILE"]), \
                    mock.patch.object(perpetual, "LOCAL", paths["local"]), \
                    mock.patch.object(perpetual, "HEARTBEAT", paths["HEARTBEAT"]), \
                    mock.patch.object(perpetual, "ROUNDS", paths["ROUNDS"]), \
                    mock.patch.object(perpetual, "DASHBOARD", paths["DASHBOARD"]), \
                    mock.patch.object(perpetual, "pid_alive", return_value=True), \
                    mock.patch.object(perpetual.os, "kill") as kill, \
                    redirect_stdout(out):
                code = perpetual.cmd_stop()
            self.assertEqual(code, 0)
            kill.assert_called_once_with(424242, 15)
            self.assertIn("stopped pid=424242", out.getvalue())
            self.assertFalse(paths["PIDFILE"].exists())

    def test_read_rounds_skips_invalid_rows(self):
        with tempfile.TemporaryDirectory() as work:
            paths = self._temp_paths(work)
            paths["ROUNDS"].parent.mkdir(parents=True, exist_ok=True)
            paths["ROUNDS"].write_text("\n".join([
                json.dumps({"round": 1, "lane": "claims"}),
                "not json",
                "[]",
                json.dumps({"round": 2, "lane": "counts"}),
            ]) + "\n", encoding="utf-8")
            with mock.patch.object(perpetual, "ROUNDS", paths["ROUNDS"]):
                rows = perpetual.read_rounds()
        self.assertEqual([row["round"] for row in rows], [1, 2])

    def test_render_dashboard_shows_no_findings_message(self):
        with tempfile.TemporaryDirectory() as work:
            paths = self._temp_paths(work)
            paths["ROUNDS"].parent.mkdir(parents=True, exist_ok=True)
            paths["ROUNDS"].write_text(json.dumps({
                "round": 1, "lane": "claims", "gate": "ok", "new_findings": 0,
                "elapsed_ms": 5, "model": "tier0", "tokens_in": 0, "tokens_out": 0, "findings": [],
            }) + "\n", encoding="utf-8")
            with mock.patch.object(perpetual, "ROUNDS", paths["ROUNDS"]), \
                    mock.patch.object(perpetual, "HEARTBEAT", paths["HEARTBEAT"]), \
                    mock.patch.object(perpetual, "DASHBOARD", paths["DASHBOARD"]):
                perpetual.render_dashboard()
            dashboard = paths["DASHBOARD"].read_text(encoding="utf-8")
        self.assertIn("Находок в последнем раунде нет.", dashboard)
        self.assertNotIn("<ul></ul>", dashboard)

    def test_dashboard_distinguishes_unmeasured_and_zero_usage(self):
        rows = [{"model": model, "usage_known": known, "tokens_in": 0, "tokens_out": out}
                for model, known, out in (("measured", True, 0), ("unknown", False, 0),
                                          ("partial", True, None))]
        with tempfile.TemporaryDirectory() as work:
            paths = self._temp_paths(work)
            with mock.patch.object(perpetual, "read_rounds", return_value=rows), \
                    mock.patch.object(perpetual, "HEARTBEAT", paths["HEARTBEAT"]), \
                    mock.patch.object(perpetual, "DASHBOARD", paths["DASHBOARD"]):
                perpetual.render_dashboard()
            page = paths["DASHBOARD"].read_text(encoding="utf-8")
        self.assertIn("<td>measured</td><td>0</td>", page)
        self.assertIn("<td>unknown</td><td>—</td>", page)
        self.assertIn("<td>partial</td><td>—</td>", page)

    def test_perpetual_snapshot_marks_corrupt_rounds(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            state = root / "state" / "tasks" / "perpetual"
            state.mkdir(parents=True)
            (state / "perpetual-rounds.jsonl").write_text("not json\n[]\n", encoding="utf-8")
            snapshot = perpetual.perpetual_snapshot(str(root))
        self.assertEqual(snapshot["rounds"], 0)
        self.assertIn("invalid_rounds", snapshot.get("error", ""))

    def test_cmd_status_tolerates_corrupt_heartbeat_and_rounds(self):
        with tempfile.TemporaryDirectory() as work:
            paths = self._temp_paths(work)
            paths["ROUNDS"].parent.mkdir(parents=True, exist_ok=True)
            paths["ROUNDS"].write_text("not json\n" + json.dumps({"round": 1}) + "\n", encoding="utf-8")
            paths["HEARTBEAT"].write_text("{broken", encoding="utf-8")
            out = io.StringIO()
            with mock.patch.object(perpetual, "ROUNDS", paths["ROUNDS"]), \
                    mock.patch.object(perpetual, "HEARTBEAT", paths["HEARTBEAT"]), \
                    mock.patch.object(perpetual, "PIDFILE", paths["PIDFILE"]), \
                    mock.patch.object(perpetual, "DASHBOARD", paths["DASHBOARD"]), \
                    redirect_stdout(out):
                code = perpetual.cmd_status()
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("error=JSONDecodeError", text)
        self.assertIn("rounds: 1", text)

    def test_snapshots_accept_string_root(self):
        def json_runner(argv):
            return {"ok": False, "error": "offline"}

        def text_runner(argv):
            return {"ok": False, "error": "offline"}

        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            snapshot = perpetual.perpetual_snapshot(str(root))
            collected = perpetual.collect_snapshot(root=str(root), json_runner=json_runner,
                                                   text_runner=text_runner)
        self.assertEqual(snapshot["state"], "unknown")
        self.assertEqual(collected["root"], str(root.resolve()))
        self.assertEqual(collected["orca"]["status"], "unavailable")
        self.assertEqual(collected["models"]["openrouter"]["paid_calls"], 0)

    def test_render_handles_malformed_snapshot_types(self):
        snapshot = {
            "perpetual": None,
            "orca": {"agents": None, "workers": "bad", "worktrees": "?"},
            "opencode": None,
            "opencode_sessions": None,
            "models": {
                "openrouter": {"free_models": None},
                "basalt": {"models": [None, 123, "basalt/mistral5"]},
            },
            "registry": {"basalt_loaded": "mistral5"},
        }
        screen = perpetual.render(snapshot, width=80, unicode=False)
        self.assertIn("HACHINOSU", screen)
        self.assertIn("HACHINOSU", perpetual.render({"orca": {"agents": None}}, width=80, unicode=False))
        self.assertIn("HACHINOSU", perpetual.render(None, width=80, unicode=False))

    def test_free_model_ids_rejects_prefix_suffixes(self):
        text = "\n".join([
            "openrouter/foo:free-thinking",
            "openrouter/bar-free-extra",
            "openrouter/ok:free",
            "openrouter/other-free",
        ])
        self.assertEqual(perpetual.free_model_ids(text), ["openrouter/ok:free", "openrouter/other-free"])
        self.assertEqual(perpetual.free_model_ids(
            "openrouter/foo:free-thinking\nopenrouter/bar-free-extra\n"), [])

    def test_heartbeat_state_reports_parse_error(self):
        errors = []
        state, age, alive, live = perpetual.heartbeat_state(
            {"ts": "bad", "state": "running", "pid": 0}, errors)
        self.assertIsNone(age)
        self.assertFalse(live)
        self.assertIn("heartbeat:ValueError", errors)

    def test_render_dashboard_reports_bad_heartbeat(self):
        with tempfile.TemporaryDirectory() as work:
            paths = self._temp_paths(work)
            paths["HEARTBEAT"].write_text("{broken", encoding="utf-8")
            with mock.patch.object(perpetual, "ROUNDS", paths["ROUNDS"]), \
                    mock.patch.object(perpetual, "HEARTBEAT", paths["HEARTBEAT"]), \
                    mock.patch.object(perpetual, "DASHBOARD", paths["DASHBOARD"]):
                perpetual.render_dashboard()
            dashboard = paths["DASHBOARD"].read_text(encoding="utf-8")
        self.assertIn("Heartbeat error: JSONDecodeError", dashboard)

    def test_pick_model_reports_error_and_falls_back(self):
        errors = []
        stderr = io.StringIO()
        with mock.patch.object(perpetual.http.client, "HTTPConnection",
                                side_effect=OSError("offline")), \
                mock.patch.object(sys, "stderr", new=stderr):
            model = perpetual.pick_model("auto", errors)
        self.assertEqual(model, "qwen4-35b-a3b")
        self.assertTrue(errors)
        self.assertIn("OSError", errors[0])
        self.assertIn("Basalt unavailable", stderr.getvalue())

    def test_lane_reviewer_timeout_is_parameterized_and_reported(self):
        timeouts = []

        class FakeConnection:
            def __init__(self, host, port, timeout=None):
                timeouts.append(timeout)

            def connect(self):
                pass

            def request(self, method, url, body=None, headers=None):
                raise TimeoutError("timed out")

            def close(self):
                return None

        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "wiki").mkdir()
            (root / "wiki" / "a.md").write_text("текст без доказательств", encoding="utf-8")
            with mock.patch.object(perpetual, "ROOT", root), \
                    mock.patch.object(perpetual.http.client, "HTTPConnection", FakeConnection):
                findings, gate, extra = perpetual.lane_reviewer(0, "mistral5", timeout=777)
                default_findings, default_gate, _ = perpetual.lane_reviewer(0, "mistral5")
        self.assertEqual(timeouts, [777, perpetual.REVIEW_TIMEOUT])
        self.assertGreaterEqual(perpetual.REVIEW_TIMEOUT, 600)
        self.assertEqual(gate, "fail")
        self.assertEqual(default_gate, "fail")
        self.assertIn("TimeoutError", findings[0]["claim"])
        self.assertIn("777", findings[0]["evidence"])
        self.assertIn("TimeoutError", default_findings[0]["claim"])
        self.assertEqual(extra["model"], "mistral5")
        self.assertIs(extra["usage_known"], False)
        self.assertIsNone(extra["tokens_in"])
        self.assertIsNone(extra["tokens_out"])

    def _reviewer_calls(self, connections, sleep):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "wiki").mkdir()
            (root / "wiki" / "a.md").write_text("proof", encoding="utf-8")
            with mock.patch.object(perpetual, "ROOT", root), \
                    mock.patch.object(perpetual.http.client, "HTTPConnection", side_effect=connections) as open_conn, \
                    mock.patch("time.sleep", side_effect=sleep) as sleeper:
                findings, gate, extra = perpetual.lane_reviewer(0, "local")
        return findings, gate, extra, open_conn, sleeper

    def test_reviewer_retries_pre_send_failure_and_429_with_fresh_connection(self):
        refused, limited, ok = (mock.Mock(), mock.Mock(), mock.Mock())
        refused.connect.side_effect = ConnectionRefusedError("not listening")
        limited.getresponse.return_value.status = 429
        limited.getresponse.return_value.getheader.return_value = "5"
        ok.getresponse.return_value.status = 200
        finding = {"severity": "МЕЛ", "claim": "line", "evidence": "path:1"}
        ok.getresponse.return_value.read.return_value = json.dumps({
            "choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps({"verdict": "ok-with-proof", "findings": [finding]})}}],
            "usage": {"prompt_tokens": 9, "completion_tokens": 3},
        }).encode()

        def verify_closed(delay):
            (refused if delay == 2 else limited).close.assert_called_once()

        findings, gate, extra, open_conn, sleeper = self._reviewer_calls(
            [refused, limited, ok], verify_closed)
        self.assertEqual(findings, [finding])
        self.assertEqual(gate, "ok")
        self.assertEqual((extra["tool_calls"], extra["tokens_in"], extra["tokens_out"]), (3, 9, 3))
        self.assertEqual(open_conn.call_count, 3)
        self.assertEqual(sleeper.call_args_list, [mock.call(2), mock.call(5)])
        refused.request.assert_not_called()
        limited.getresponse.return_value.read.assert_not_called()
        limited.getresponse.return_value.close.assert_called_once()
        self.assertEqual(limited.request.call_args, ok.request.call_args)
        self.assertEqual(ok.request.call_args.args[:2], ("POST", "/v1/chat/completions"))
        ok.close.assert_called_once()

    def test_reviewer_does_not_retry_possible_execution_or_nontransient_status(self):
        for stage in ("request", "getresponse", "read", "503", "401", "429", "json"):
            with self.subTest(stage=stage):
                conn = mock.Mock()
                response = conn.getresponse.return_value
                response.status = int(stage) if stage.isdecimal() else 200
                response.getheader.return_value = "60"
                response.read.return_value = b"not JSON"
                if stage in ("request", "getresponse"):
                    getattr(conn, stage).side_effect = ConnectionResetError("connection reset")
                elif stage == "read":
                    response.read.side_effect = TimeoutError("timed out")
                _, gate, extra, open_conn, sleeper = self._reviewer_calls([conn], None)
                self.assertEqual(gate, "fail")
                self.assertEqual(extra["tool_calls"], 1)
                self.assertFalse(extra["usage_known"])
                open_conn.assert_called_once()
                conn.close.assert_called_once()
                sleeper.assert_not_called()

    def test_run_one_forwards_review_timeout(self):
        seen = Path(tempfile.mkdtemp()) / "findings-seen.json"
        self.addCleanup(shutil.rmtree, seen.parent, ignore_errors=True)
        with mock.patch.object(perpetual, "heartbeat"), \
                mock.patch.object(perpetual, "append_round"), \
                mock.patch.object(perpetual, "render_dashboard"), \
                mock.patch.object(perpetual, "SEEN_FINDINGS", seen), \
                mock.patch.object(perpetual, "lane_reviewer", return_value=([], "ok", {"model": "m"})) as reviewer, \
                redirect_stdout(io.StringIO()):
            rec = perpetual.run_one(3, "reviewer", "m", review_timeout=777)
        self.assertEqual(rec["gate"], "ok")
        reviewer.assert_called_once_with(3, "m", timeout=777)

    @unittest.skipUnless(os.name == "nt", "Windows console flags test")
    def test_child_process_kwargs_hide_console_on_windows(self):
        kwargs = perpetual.child_process_kwargs()
        self.assertTrue(kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW)

    @unittest.skipUnless(os.name == "nt", "Windows console flags test")
    def test_process_command_line_hides_console(self):
        completed = mock.Mock(returncode=0, stdout="python tools/perpetual.py\n", stderr="")
        with mock.patch.object(perpetual.subprocess, "run", return_value=completed) as runner:
            self.assertEqual(perpetual.process_command_line(123), "python tools/perpetual.py")
        kwargs = runner.call_args.kwargs
        self.assertTrue(kwargs.get("creationflags", 0) & subprocess.CREATE_NO_WINDOW)

    @unittest.skipUnless(os.name == "nt", "Windows console flags test")
    def test_lane_claims_hides_console(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "wiki").mkdir()
            (root / "wiki" / "a.md").write_text("x\n", encoding="utf-8")
            (root / "tools").mkdir()
            completed = mock.Mock(returncode=0, stdout="", stderr="")
            with mock.patch.object(perpetual.subprocess, "run", return_value=completed) as runner:
                findings, gate = perpetual.lane_claims(1, root)
            self.assertEqual((findings, gate), ([], "ok"))
            self.assertEqual(runner.call_count, 3)
            for call in runner.call_args_list:
                self.assertTrue(call.kwargs.get("creationflags", 0) & subprocess.CREATE_NO_WINDOW)

    @unittest.skipUnless(os.name == "nt", "Windows console flags test")
    def test_command_helpers_hide_console(self):
        completed = mock.Mock(returncode=0, stdout="{}", stderr="")
        with mock.patch.object(perpetual.subprocess, "run", return_value=completed) as runner:
            perpetual.command_json([sys.executable, "-c", "print('{}')"])
            perpetual.command_text([sys.executable, "-c", "print('{}')"])
        self.assertEqual(runner.call_count, 2)
        for call in runner.call_args_list:
            self.assertTrue(call.kwargs.get("creationflags", 0) & subprocess.CREATE_NO_WINDOW)


class LoopConfigIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.local = self.base / "local"
        self.local.mkdir(parents=True)
        self.state = self.base / "state" / "tasks" / "perpetual"
        self.state.mkdir(parents=True)
        self.rounds = self.state / "perpetual-rounds.jsonl"
        self.heartbeat = self.local / "perpetual-heartbeat.json"
        self.stopfile = self.local / "perpetual.stop"
        self.dashboard = self.local / "perpetual-quality.html"
        self.default_config = self.state / "loop.json"
        self.loop_dir = self.state / "loop"

    def write_config(self, data, path=None):
        target = Path(path) if path is not None else self.default_config
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return target

    def stack(self, stack):
        stack.enter_context(mock.patch.object(perpetual, "ROUNDS", self.rounds))
        stack.enter_context(mock.patch.object(perpetual, "LOCAL", self.local))
        stack.enter_context(mock.patch.object(perpetual, "HEARTBEAT", self.heartbeat))
        stack.enter_context(mock.patch.object(perpetual, "STOPFILE", self.stopfile))
        stack.enter_context(mock.patch.object(perpetual, "DASHBOARD", self.dashboard))
        stack.enter_context(mock.patch.object(perpetual, "LOOP_CONFIG", self.default_config))
        stack.enter_context(mock.patch.object(perpetual, "pick_model", return_value="mistral5"))
        return stack

    @staticmethod
    def round_record(round_no, lane, gate="ok", findings=None, usage_known=False,
                      tokens_in=0, tokens_out=0, elapsed_ms=10, new_findings=None):
        count = len(findings or []) if new_findings is None else new_findings
        return {
            "round": round_no, "lane": lane, "gate": gate,
            "outcome": "continue" if gate == "ok" else "blocked",
            "elapsed_ms": elapsed_ms, "findings": findings or [],
            "new_findings": count, "model": "tier0",
            "tokens_in": tokens_in, "tokens_out": tokens_out,
            "usage_known": usage_known,
        }

    def test_default_loop_json_limits_rounds_and_records_autonomy(self):
        self.write_config({
            "autonomy_level": "bounded",
            "stop_rules": {"max_rounds": 2},
        })
        calls = []

        def fake_run_one(round_no, lane, model):
            calls.append((round_no, lane))
            return self.round_record(round_no, lane, new_findings=1)

        args = SimpleNamespace(rounds=0, model="auto", delay=0, stop_after_empty=0)
        out = io.StringIO()
        with ExitStack() as stack:
            self.stack(stack)
            stack.enter_context(mock.patch.object(perpetual, "run_one", side_effect=fake_run_one))
            stack.enter_context(redirect_stdout(out))
            code = perpetual.cmd_run(args)
        self.assertEqual(code, 0)
        self.assertEqual([round_no for round_no, _ in calls], [1, 2])
        self.assertIn("max_rounds", out.getvalue())
        hb = json.loads(self.heartbeat.read_text(encoding="utf-8"))
        self.assertEqual(hb["state"], "stopped")
        self.assertEqual(hb["reason"], "max_rounds")
        snapshot = json.loads((self.loop_dir / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(snapshot["autonomy_level"], "bounded")
        self.assertEqual(snapshot["config"]["stop_rules"]["max_rounds"], 2)
        status = perpetual.loop_control.LoopControl(self.loop_dir).status()
        self.assertEqual(status["status"], "ACCEPTED")

    def test_explicit_loop_config_and_persistence_rounds_are_used_and_restored(self):
        custom_rounds = self.state / "custom-rounds.jsonl"
        custom_journal = self.base / "custom-loop"
        config_path = self.write_config({
            "autonomy_level": "autonomous",
            "persistence": {
                "rounds": str(custom_rounds),
                "journal": str(custom_journal),
            },
            "stop_rules": {"max_rounds": 1},
        }, self.base / "custom.json")
        calls = []

        def fake_run_one(round_no, lane, model):
            calls.append(round_no)
            return self.round_record(round_no, lane, new_findings=1)

        args = SimpleNamespace(rounds=0, model="auto", delay=0, stop_after_empty=0,
                                loop_config=str(config_path))
        with ExitStack() as stack:
            self.stack(stack)
            stack.enter_context(mock.patch.object(perpetual, "run_one", side_effect=fake_run_one))
            stack.enter_context(redirect_stdout(io.StringIO()))
            code = perpetual.cmd_run(args)
            rounds_after = perpetual.ROUNDS
        self.assertEqual(code, 0)
        self.assertEqual(calls, [1])
        self.assertEqual(rounds_after, self.rounds)
        self.assertTrue((custom_journal / "journal.jsonl").is_file())
        snapshot = json.loads((custom_journal / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(snapshot["path"], str(config_path))
        self.assertEqual(snapshot["autonomy_level"], "autonomous")
        self.assertEqual(snapshot["config"]["persistence"]["rounds"], str(custom_rounds))
        self.assertFalse(self.loop_dir.exists())

    def test_loop_control_blocks_after_repeated_failure_and_stops(self):
        self.write_config({
            "autonomy_level": "bounded",
            "stop_rules": {"max_rounds": 5},
        })
        finding = {
            "severity": "СУЩ", "claim": "same failure", "evidence": "same evidence",
        }
        calls = []

        def fake_run_one(round_no, lane, model):
            calls.append(round_no)
            return self.round_record(round_no, lane, gate="fail", findings=[finding])

        args = SimpleNamespace(rounds=0, model="auto", delay=0, stop_after_empty=0)
        out = io.StringIO()
        with ExitStack() as stack:
            self.stack(stack)
            stack.enter_context(mock.patch.object(perpetual, "run_one", side_effect=fake_run_one))
            stack.enter_context(redirect_stdout(out))
            code = perpetual.cmd_run(args)
        self.assertEqual(code, 1)
        self.assertEqual(calls, [1, 2])
        text = out.getvalue()
        self.assertIn("loop control BLOCKED", text)
        self.assertIn("repeated_failure_signature", text)
        hb = json.loads(self.heartbeat.read_text(encoding="utf-8"))
        self.assertEqual(hb["reason"], "loop_control:BLOCKED")
        control = perpetual.loop_control.LoopControl(self.loop_dir)
        status = control.status()
        self.assertEqual(status["status"], "BLOCKED")
        self.assertEqual(status["attempt"], 2)
        self.assertIn("repeated_failure_signature", status["last"]["reason"])
        records = [json.loads(line) for line in
                   (self.loop_dir / "journal.jsonl").read_text(encoding="utf-8").splitlines()]
        for record in records:
            for field in ("attempt", "commit", "diff_sha256",
                          "failure_signature", "status", "reason"):
                self.assertIn(field, record)

    def test_loop_control_blocks_at_three_distinct_failures(self):
        self.write_config({
            "stop_rules": {"max_rounds": 5},
        })
        calls = []

        def fake_run_one(round_no, lane, model):
            calls.append(round_no)
            finding = {"severity": "СУЩ", "claim": f"failure {round_no}",
                       "evidence": "detail"}
            return self.round_record(round_no, lane, gate="fail", findings=[finding])

        args = SimpleNamespace(rounds=0, model="auto", delay=0, stop_after_empty=0)
        out = io.StringIO()
        with ExitStack() as stack:
            self.stack(stack)
            stack.enter_context(mock.patch.object(perpetual, "run_one", side_effect=fake_run_one))
            stack.enter_context(redirect_stdout(out))
            code = perpetual.cmd_run(args)
        self.assertEqual(code, 1)
        self.assertEqual(calls, [1, 2, 3])
        self.assertIn("attempts_exhausted", out.getvalue())
        self.assertEqual(
            perpetual.loop_control.LoopControl(self.loop_dir).status()["status"],
            "BLOCKED")

    def test_bounded_reviewer_stops_on_missing_usage_but_not_measured_zero(self):
        self.write_config({"stop_rules": {"max_tokens": 100}})
        calls = []

        def fake_run_one(round_no, lane, model):
            calls.append(lane)
            return self.round_record(round_no, lane, new_findings=1,
                                     usage_known=len(calls) == 2,
                                     tokens_in=0, tokens_out=0 if len(calls) == 2 else None)

        args = SimpleNamespace(rounds=5, model="auto", delay=0, stop_after_empty=0)
        with ExitStack() as stack:
            self.stack(stack)
            stack.enter_context(mock.patch.object(perpetual, "LANES", ("claims", "reviewer", "reviewer")))
            stack.enter_context(mock.patch.object(perpetual, "run_one", side_effect=fake_run_one))
            stack.enter_context(redirect_stdout(io.StringIO()))
            code = perpetual.cmd_run(args)
        self.assertEqual(calls, ["claims", "reviewer", "reviewer"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(self.heartbeat.read_text(encoding="utf-8"))["reason"],
                         "usage_unknown")

    def test_stop_rules_max_tokens_and_max_wall_seconds(self):
        self.write_config({"stop_rules": {"max_tokens": 100}})
        calls = []

        def fake_run_one(round_no, lane, model):
            calls.append(round_no)
            return self.round_record(
                round_no, lane, new_findings=1, usage_known=True,
                tokens_in=60, tokens_out=60)

        args = SimpleNamespace(rounds=0, model="auto", delay=0, stop_after_empty=0)
        out = io.StringIO()
        with ExitStack() as stack:
            self.stack(stack)
            stack.enter_context(mock.patch.object(perpetual, "run_one", side_effect=fake_run_one))
            stack.enter_context(redirect_stdout(out))
            code = perpetual.cmd_run(args)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [1])
        self.assertIn("max_tokens", out.getvalue())
        self.assertEqual(
            json.loads(self.heartbeat.read_text(encoding="utf-8"))["reason"],
            "max_tokens")

        self.write_config({"stop_rules": {"max_wall_seconds": 1}})
        calls.clear()
        out = io.StringIO()
        with ExitStack() as stack:
            self.stack(stack)
            stack.enter_context(mock.patch.object(perpetual, "run_one", side_effect=fake_run_one))
            stack.enter_context(mock.patch.object(
                perpetual.time, "monotonic", side_effect=[0.0, 0.1, 1.5]))
            stack.enter_context(redirect_stdout(out))
            code = perpetual.cmd_run(args)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [1])
        self.assertIn("max_wall_seconds", out.getvalue())
        self.assertEqual(
            json.loads(self.heartbeat.read_text(encoding="utf-8"))["reason"],
            "max_wall_seconds")

    def test_stop_rules_max_empty_rounds(self):
        self.write_config({"stop_rules": {"max_empty_rounds": 1}})
        calls = []

        def fake_run_one(round_no, lane, model):
            calls.append(round_no)
            return self.round_record(round_no, lane, new_findings=0)

        args = SimpleNamespace(rounds=0, model="auto", delay=0, stop_after_empty=0)
        out = io.StringIO()
        with ExitStack() as stack:
            self.stack(stack)
            stack.enter_context(mock.patch.object(perpetual, "run_one", side_effect=fake_run_one))
            stack.enter_context(redirect_stdout(out))
            code = perpetual.cmd_run(args)
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), len(perpetual.LANES))
        self.assertIn("max_empty_rounds", out.getvalue())
        self.assertEqual(
            json.loads(self.heartbeat.read_text(encoding="utf-8"))["reason"],
            "max_empty_rounds")

    def test_without_loop_json_behavior_is_unchanged(self):
        calls = []

        def fake_run_one(round_no, lane, model):
            calls.append(round_no)
            return self.round_record(round_no, lane, new_findings=1)

        args = SimpleNamespace(rounds=2, model="auto", delay=0, stop_after_empty=2)
        with ExitStack() as stack:
            self.stack(stack)
            stack.enter_context(mock.patch.object(perpetual, "run_one", side_effect=fake_run_one))
            stack.enter_context(redirect_stdout(io.StringIO()))
            code = perpetual.cmd_run(args)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [1, 2])
        self.assertFalse(self.loop_dir.exists())
        hb = json.loads(self.heartbeat.read_text(encoding="utf-8"))
        self.assertNotIn("reason", hb)

    def test_round_record_has_loop_metadata_only_with_loop_config(self):
        with ExitStack() as stack:
            self.stack(stack)
            stack.enter_context(mock.patch.object(
                perpetual, "lane_claims", return_value=([], "ok")))
            stack.enter_context(redirect_stdout(io.StringIO()))
            code = perpetual.cmd_run(
                SimpleNamespace(rounds=1, model="auto", delay=0, stop_after_empty=2))
        self.assertEqual(code, 0)
        rows = [json.loads(line) for line in
                self.rounds.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertNotIn("autonomy_level", rows[0])
        self.assertNotIn("loop_control", rows[0])

        self.write_config({
            "autonomy_level": "autonomous",
            "stop_rules": {"max_rounds": 1},
        })
        with ExitStack() as stack:
            self.stack(stack)
            stack.enter_context(mock.patch.object(
                perpetual, "lane_counts", return_value=([], "ok")))
            stack.enter_context(redirect_stdout(io.StringIO()))
            code = perpetual.cmd_run(
                SimpleNamespace(rounds=0, model="auto", delay=0, stop_after_empty=0))
        self.assertEqual(code, 0)
        rows = [json.loads(line) for line in
                self.rounds.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["autonomy_level"], "autonomous")
        self.assertTrue(rows[1]["loop_control"])
        self.assertEqual(rows[1]["lane"], "counts")
        self.assertEqual(rows[1]["decision"], "stop")
        self.assertEqual(rows[1]["stop_reason"], "max_rounds")
        self.assertEqual(rows[1]["loop_status"], "ACCEPTED")

    def test_round_record_persists_retry_and_stop_decisions_on_failure(self):
        self.write_config({
            "autonomy_level": "bounded",
            "stop_rules": {"max_rounds": 2},
        })
        claims_finding = {"severity": "СУЩ", "claim": "claims problem",
                           "evidence": "detail"}
        counts_finding = {"severity": "СУЩ", "claim": "counts problem",
                           "evidence": "detail"}
        args = SimpleNamespace(model="auto", delay=0, stop_after_empty=0)
        out = io.StringIO()
        with ExitStack() as stack:
            self.stack(stack)
            stack.enter_context(mock.patch.object(
                perpetual, "lane_claims", return_value=([claims_finding], "fail")))
            stack.enter_context(mock.patch.object(
                perpetual, "lane_counts", return_value=([counts_finding], "fail")))
            stack.enter_context(redirect_stdout(out))
            code = perpetual.cmd_run(args)
        self.assertEqual(code, 0)
        rows = [json.loads(line) for line in
                self.rounds.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["lane"], "claims")
        self.assertEqual(rows[0]["decision"], "retry")
        self.assertEqual(rows[0]["loop_status"], "REPAIR")
        self.assertEqual(rows[0]["autonomy_level"], "bounded")
        self.assertEqual(rows[1]["lane"], "counts")
        self.assertEqual(rows[1]["decision"], "stop")
        self.assertEqual(rows[1]["stop_reason"], "max_rounds")
        self.assertIn("max_rounds", out.getvalue())

    def test_loop_control_flag_without_loop_json_enables_journal(self):
        finding = {"severity": "КРИТ", "claim": "boom", "evidence": "same"}
        calls = []

        def fake_run_one(round_no, lane, model):
            calls.append(round_no)
            return self.round_record(round_no, lane, gate="fail", findings=[finding])

        args = SimpleNamespace(rounds=0, model="auto", delay=0,
                                stop_after_empty=0, loop_control=True)
        out = io.StringIO()
        with ExitStack() as stack:
            self.stack(stack)
            stack.enter_context(mock.patch.object(perpetual, "run_one", side_effect=fake_run_one))
            stack.enter_context(redirect_stdout(out))
            code = perpetual.cmd_run(args)
        self.assertEqual(code, 1)
        self.assertEqual(calls, [1, 2])
        self.assertTrue((self.loop_dir / "journal.jsonl").is_file())
        snapshot = json.loads((self.loop_dir / "config.json").read_text(encoding="utf-8"))
        self.assertFalse(snapshot["exists"])
        self.assertEqual(snapshot["autonomy_level"], "review-only")

    def test_invalid_loop_config_exits_2_before_model_or_rounds(self):
        self.write_config({"stop_rules": {"max_rounds": -1}})
        args = SimpleNamespace(rounds=2, model="auto", delay=0, stop_after_empty=1)
        err = io.StringIO()
        with ExitStack() as stack:
            self.stack(stack)
            pick = stack.enter_context(mock.patch.object(perpetual, "pick_model"))
            run = stack.enter_context(mock.patch.object(perpetual, "run_one"))
            stack.enter_context(mock.patch.object(sys, "stderr", new=err))
            code = perpetual.cmd_run(args)
        self.assertEqual(code, 2)
        self.assertIn("stop_rules.max_rounds", err.getvalue())
        pick.assert_not_called()
        run.assert_not_called()
        self.assertFalse(self.loop_dir.exists())

    def test_explicit_missing_loop_config_exits_2(self):
        args = SimpleNamespace(rounds=1, model="auto", delay=0, stop_after_empty=0,
                                loop_config=str(self.base / "missing.json"))
        err = io.StringIO()
        with ExitStack() as stack:
            self.stack(stack)
            pick = stack.enter_context(mock.patch.object(perpetual, "pick_model"))
            run = stack.enter_context(mock.patch.object(perpetual, "run_one"))
            stack.enter_context(mock.patch.object(sys, "stderr", new=err))
            code = perpetual.cmd_run(args)
        self.assertEqual(code, 2)
        self.assertIn("loop config not found", err.getvalue())
        pick.assert_not_called()
        run.assert_not_called()

    def test_daemon_forwards_loop_config_and_loop_control(self):
        config_path = self.write_config({"autonomy_level": "bounded"})
        pidfile = self.local / "perpetual.pid"
        logfile = self.local / "perpetual.log"
        args = SimpleNamespace(model="auto", delay=0.5, stop_after_empty=0,
                                review_timeout=perpetual.REVIEW_TIMEOUT,
                                loop_config=str(config_path), loop_control=True)
        proc = mock.Mock(pid=4321)
        out = io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(perpetual, "PIDFILE", pidfile))
            stack.enter_context(mock.patch.object(perpetual, "STOPFILE", self.stopfile))
            stack.enter_context(mock.patch.object(perpetual, "LOGFILE", logfile))
            stack.enter_context(mock.patch.object(perpetual, "LOOP_CONFIG", self.default_config))
            stack.enter_context(mock.patch.object(perpetual, "DASHBOARD", self.dashboard))
            popen = stack.enter_context(
                mock.patch.object(perpetual.subprocess, "Popen", return_value=proc))
            stack.enter_context(redirect_stdout(out))
            code = perpetual.cmd_daemon(args)
        self.assertEqual(code, 0)
        argv = popen.call_args.args[0]
        self.assertIn("--loop-config", argv)
        self.assertEqual(argv[argv.index("--loop-config") + 1], str(config_path))
        self.assertIn("--loop-control", argv)
        self.assertEqual(pidfile.read_text(encoding="utf-8"), "4321")
        self.assertIn("perpetual started pid=4321", out.getvalue())

    def test_daemon_without_loop_config_keeps_child_argv(self):
        pidfile = self.local / "perpetual.pid"
        logfile = self.local / "perpetual.log"
        args = SimpleNamespace(model="auto", delay=0.5, stop_after_empty=0,
                                review_timeout=perpetual.REVIEW_TIMEOUT)
        proc = mock.Mock(pid=4322)
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(perpetual, "PIDFILE", pidfile))
            stack.enter_context(mock.patch.object(perpetual, "STOPFILE", self.stopfile))
            stack.enter_context(mock.patch.object(perpetual, "LOGFILE", logfile))
            stack.enter_context(mock.patch.object(perpetual, "LOOP_CONFIG", self.default_config))
            popen = stack.enter_context(
                mock.patch.object(perpetual.subprocess, "Popen", return_value=proc))
            stack.enter_context(redirect_stdout(io.StringIO()))
            code = perpetual.cmd_daemon(args)
        self.assertEqual(code, 0)
        argv = popen.call_args.args[0]
        self.assertNotIn("--loop-config", argv)
        self.assertNotIn("--loop-control", argv)


class FindingDedupTests(unittest.TestCase):
    def test_finding_key_normalizes_whitespace_and_ignores_invalid(self):
        base = {"severity": "СУЩ", "claim": "бэклог: пропущены номера"}
        spaced = {"severity": "СУЩ", "claim": "бэклог:  пропущены\nномера "}
        self.assertEqual(perpetual.finding_key("backlog", base),
                         perpetual.finding_key("backlog", spaced))
        self.assertNotEqual(perpetual.finding_key("backlog", base),
                            perpetual.finding_key("counts", base))
        self.assertIsNone(perpetual.finding_key("backlog", {"claim": "  "}))
        self.assertIsNone(perpetual.finding_key("backlog", "not a dict"))

    def test_dedup_counts_new_then_repeated(self):
        findings = [{"severity": "МЕЛ", "claim": "one"},
                    {"severity": "МЕЛ", "claim": "two"},
                    {"severity": "МЕЛ", "claim": ""}]
        count, keys = perpetual.dedup_findings(findings, "queue", [])
        self.assertEqual(count, 3)  # one, two и находка без ключа
        self.assertEqual(len(keys), 2)
        count2, keys2 = perpetual.dedup_findings(findings, "queue", keys)
        self.assertEqual(count2, 1)  # новый только claim-less
        self.assertEqual(keys2, [])
        count3, _ = perpetual.dedup_findings([], "queue", keys)
        self.assertEqual(count3, 0)

    def test_seen_findings_roundtrip_corruption_and_cap(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "findings-seen.json"
            self.assertEqual(perpetual.load_seen_findings(path), [])
            perpetual.save_seen_findings(["a" * 64, "b" * 64], path)
            self.assertEqual(perpetual.load_seen_findings(path), ["a" * 64, "b" * 64])
            path.write_text("{broken", encoding="utf-8")
            self.assertEqual(perpetual.load_seen_findings(path), [])
            path.write_text(json.dumps({"schema": 2, "keys": ["x"]}), encoding="utf-8")
            self.assertEqual(perpetual.load_seen_findings(path), [])
            with mock.patch.object(perpetual, "SEEN_FINDINGS_CAP", 3):
                perpetual.save_seen_findings(["1", "2", "3", "4", "5"], path)
            self.assertEqual(perpetual.load_seen_findings(path), ["3", "4", "5"])

    def test_run_one_counts_repeated_findings_as_not_new(self):
        with tempfile.TemporaryDirectory() as work:
            base = Path(work)
            local = base / "local"
            local.mkdir()
            seen = base / "state" / "tasks" / "perpetual" / "findings-seen.json"
            rounds = base / "state" / "tasks" / "perpetual" / "perpetual-rounds.jsonl"
            findings = [{"severity": "МЕЛ", "claim": "одинаковая находка",
                         "evidence": "e"}]
            appended = []
            with mock.patch.object(perpetual, "SEEN_FINDINGS", seen), \
                    mock.patch.object(perpetual, "ROUNDS", rounds), \
                    mock.patch.object(perpetual, "LOCAL", local), \
                    mock.patch.object(perpetual, "HEARTBEAT", local / "hb.json"), \
                    mock.patch.object(perpetual, "DASHBOARD", local / "d.html"), \
                    mock.patch.object(perpetual, "STOPFILE", local / "stop"), \
                    mock.patch.object(perpetual, "lane_counts",
                                      return_value=(findings, "ok")), \
                    mock.patch.object(perpetual, "append_round",
                                      side_effect=appended.append), \
                    mock.patch.object(perpetual, "render_dashboard"), \
                    redirect_stdout(io.StringIO()):
                first = perpetual.run_one(1, "counts", "auto")
                second = perpetual.run_one(2, "counts", "auto")
            self.assertEqual(first["new_findings"], 1)
            self.assertEqual(first["repeated_findings"], 0)
            self.assertEqual(second["new_findings"], 0)
            self.assertEqual(second["repeated_findings"], 1)
            self.assertEqual(second["findings"], findings)
            self.assertEqual(len(perpetual.load_seen_findings(seen)), 1)


if __name__ == "__main__":
    unittest.main()
