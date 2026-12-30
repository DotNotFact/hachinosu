import json
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "event_log.py"
sys.path.insert(0, str(ROOT / "tools"))
import event_log

TS = "2026-12-25T12:00:00Z"


def base_event(**overrides):
    event = {
        "ts": TS,
        "event": "step",
        "run_id": "run-1",
        "status": "ok",
    }
    event.update(overrides)
    return event


class EventValidationTest(unittest.TestCase):
    def test_minimal_event_is_valid_and_has_no_fake_usd(self):
        event = base_event()
        validated = event_log.validate_event(event)
        self.assertEqual(validated, event)
        self.assertNotIn("usd", validated)

    def test_closed_event_types_and_statuses(self):
        self.assertEqual(set(event_log.EVENT_TYPES),
                         {"run_start", "step", "model_call", "tool_call", "gate", "run_end"})
        self.assertEqual(set(event_log.STATUSES), {"ok", "fail", "error", "skip"})
        for event_type in event_log.EVENT_TYPES:
            for status in event_log.STATUSES:
                event = base_event(event=event_type, status=status)
                self.assertEqual(event_log.validate_event(event), event)

    def test_required_fields_are_enforced(self):
        for field in ("ts", "event", "run_id", "status"):
            with self.subTest(field=field):
                event = base_event()
                del event[field]
                with self.assertRaises(ValueError):
                    event_log.validate_event(event)
        for bad in (None, [], "event", 1):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    event_log.validate_event(bad)

    def test_timestamp_must_be_iso_utc(self):
        event_log.validate_event(base_event(ts="2026-12-25T12:00:00.123Z"))
        event_log.validate_event(base_event(ts="2026-12-25T12:00:00+00:00"))
        for bad in ("2026-12-25 12:00:00", "2026-12-25T12:00:00+03:00",
                    "2026-12-25", "", 1700000000):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    event_log.validate_event(base_event(ts=bad))

    def test_closed_enums_and_run_id(self):
        for bad in (base_event(event="unknown"),
                     base_event(status="done"),
                     base_event(run_id=""),
                     base_event(run_id="   "),
                     base_event(run_id=1)):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    event_log.validate_event(bad)

    def test_optional_fields_and_types(self):
        event = base_event(
            event="model_call", step="plan", model="provider/model",
            tokens_in=100, tokens_out=20, cache_read_tokens=50,
            cache_write_tokens=5, usd=0.01, latency_ms=250,
            skill="repo-navigator", skill_sha256="a" * 64, error="")
        self.assertEqual(event_log.validate_event(event), event)

    def test_unknown_usd_is_null_or_absent_not_zero(self):
        self.assertNotIn("usd", event_log.validate_event(base_event()))
        self.assertIsNone(event_log.validate_event(base_event(usd=None))["usd"])
        self.assertEqual(event_log.validate_event(base_event(usd=0))["usd"], 0)

    def test_invalid_token_counters_rejected(self):
        for field in event_log.TOKEN_FIELDS:
            for bad in (True, -1, 1.5, "10", None):
                with self.subTest(field=field, bad=bad):
                    with self.assertRaises(ValueError):
                        event_log.validate_event(base_event(**{field: bad}))

    def test_invalid_usd_and_latency_rejected(self):
        for bad in (-1, True, "0.1", float("nan"), float("inf")):
            with self.subTest(usd=bad):
                with self.assertRaises(ValueError):
                    event_log.validate_event(base_event(usd=bad))
        for bad in (-1, True, "10", float("nan"), float("inf")):
            with self.subTest(latency_ms=bad):
                with self.assertRaises(ValueError):
                    event_log.validate_event(base_event(latency_ms=bad))

    def test_text_fields_and_skill_sha256(self):
        for field in ("step", "model", "skill", "error"):
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    event_log.validate_event(base_event(**{field: 1}))
        for bad in ("A" * 64, "a" * 63, "g" * 64, "", 1, None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    event_log.validate_event(base_event(skill_sha256=bad))

    def test_extra_fields_are_allowed(self):
        event = base_event(extra="value")
        self.assertEqual(event_log.validate_event(event), event)


def fake_email(user, domain):
    return user + "@" + domain


class EventRedactionTest(unittest.TestCase):
    def test_redacts_tokens_emails_and_windows_user_paths(self):
        win_user = "C:" + "\\" + "Users"
        text = ("ghp_ABC123secret github_pat_XYZ789 sk-live-123 Bearer tok.en-1 "
                + fake_email("user", "example.com") + " "
                + win_user + "\\Alice\\project\\file.txt")
        clean = event_log.redact(text)
        for secret in ("ghp_ABC123secret", "github_pat_XYZ789", "sk-live-123",
                        "tok.en-1", fake_email("user", "example.com"), "Alice"):
            self.assertNotIn(secret, clean)
        self.assertIn("Bearer [REDACTED]", clean)
        self.assertIn(win_user + "\\<redacted>\\project\\file.txt", clean)

    def test_redacts_all_github_token_prefixes(self):
        for prefix in ("ghp_", "gho_", "ghu_", "ghs_", "ghr_"):
            with self.subTest(prefix=prefix):
                clean = event_log.redact(f"{prefix}abc123")
                self.assertEqual(clean, "[REDACTED]")

    def test_redacts_named_secret_keys_and_nested_values(self):
        payload = {
            "run_id": "r1",
            "tokens_in": 10,
            "tokens_out": 2,
            "cache_read_tokens": 5,
            "cache_write_tokens": 1,
            "api_key": "key-value-1",
            "token": "tok-value-2",
            "secret": "sec-value-3",
            "password": "pass-value-4",
            "authorization": "Bearer auth-value-5",
            "nested": [{"API_KEY": "nested-key-6", "note": "mail " + fake_email("a", "b.co")}],
            "count": 7,
            "ok": True,
            "nothing": None,
        }
        clean = event_log.redact(payload)
        text = json.dumps(clean)
        for secret in ("key-value-1", "tok-value-2", "sec-value-3",
                        "pass-value-4", "auth-value-5", "nested-key-6",
                        fake_email("a", "b.co")):
            self.assertNotIn(secret, text)
        self.assertEqual(clean["api_key"], "[REDACTED]")
        self.assertEqual(clean["token"], "[REDACTED]")
        self.assertEqual(clean["secret"], "[REDACTED]")
        self.assertEqual(clean["password"], "[REDACTED]")
        self.assertEqual(clean["authorization"], "[REDACTED]")
        self.assertEqual(clean["nested"][0]["API_KEY"], "[REDACTED]")
        self.assertEqual(clean["tokens_in"], 10)
        self.assertEqual(clean["tokens_out"], 2)
        self.assertEqual(clean["cache_read_tokens"], 5)
        self.assertEqual(clean["cache_write_tokens"], 1)
        self.assertEqual(clean["run_id"], "r1")
        self.assertEqual(clean["count"], 7)
        self.assertIs(clean["ok"], True)
        self.assertIsNone(clean["nothing"])

    def test_redacts_inline_named_secret_values(self):
        clean = event_log.redact(
            "Authorization: Bearer topsecret token=abc123 password: hunter2")
        for secret in ("topsecret", "abc123", "hunter2"):
            self.assertNotIn(secret, clean)
        self.assertIn("[REDACTED]", clean)

    def test_non_string_types_do_not_crash(self):
        for value in (None, True, False, 0, 1, 1.5):
            self.assertEqual(event_log.redact(value), value)
        self.assertEqual(event_log.redact([fake_email("a", "b.co"), 1, None]),
                         ["[REDACTED]", 1, None])
        self.assertEqual(event_log.redact(("ghp_secret1", 2)), ("[REDACTED]", 2))


class EventLogFilesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "events.jsonl"

    def test_append_redacts_before_write_and_read_roundtrip(self):
        win_user = "C:" + "\\" + "Users"
        event = base_event(
            event="run_end",
            error="token=ghp_SuperSecret999 mail " + fake_email("alice", "example.com")
                  + " path " + win_user + "\\Alice\\x")
        written = event_log.append_event(self.path, event)
        raw = self.path.read_text(encoding="utf-8")
        for secret in ("ghp_SuperSecret999", fake_email("alice", "example.com"), "Alice"):
            self.assertNotIn(secret, raw)
        self.assertIn("[REDACTED]", raw)
        self.assertIn(win_user + "\\<redacted>\\x", written["error"])
        self.assertEqual(event_log.read_events(self.path), [written])

    def test_append_is_append_only_and_fsyncs(self):
        first = event_log.append_event(self.path, base_event(event="run_start"))
        second = event_log.append_event(self.path, base_event(event="run_end"))
        lines = self.path.read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(line) for line in lines], [first, second])
        with mock.patch.object(event_log.os, "fsync") as fsync:
            event_log.append_event(self.path, base_event(event="gate"))
            fsync.assert_called_once()
        self.assertEqual(len(event_log.read_events(self.path)), 3)

    def test_invalid_event_is_not_written(self):
        with self.assertRaises(ValueError):
            event_log.append_event(self.path, base_event(status="done"))
        self.assertFalse(self.path.exists())
        event_log.append_event(self.path, base_event())
        with self.assertRaises(ValueError):
            event_log.append_event(self.path, base_event(event="unknown"))
        self.assertEqual(len(self.path.read_text(encoding="utf-8").splitlines()), 1)

    def test_broken_json_line_reports_line_number(self):
        self.path.write_text(
            json.dumps(base_event()) + "\n{broken\n" + json.dumps(base_event()) + "\n",
            encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            event_log.read_events(self.path)
        self.assertIn(":2:", str(ctx.exception))
        self.assertIn("invalid JSON", str(ctx.exception))

    def test_invalid_event_line_reports_line_number(self):
        self.path.write_text(
            json.dumps(base_event()) + "\n" + json.dumps(base_event(status="nope")) + "\n",
            encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            event_log.read_events(self.path)
        self.assertIn(":2:", str(ctx.exception))
        self.assertIn("status", str(ctx.exception))

    def test_empty_line_reports_line_number(self):
        self.path.write_text(json.dumps(base_event()) + "\n\n", encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            event_log.read_events(self.path)
        self.assertIn(":2:", str(ctx.exception))

    def test_read_missing_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            event_log.read_events(self.path)

    def test_validate_file_collects_all_errors(self):
        self.path.write_text(
            json.dumps(base_event()) + "\n{broken\n"
            + json.dumps(base_event(event="unknown")) + "\n",
            encoding="utf-8")
        report = event_log.validate_file(self.path)
        self.assertFalse(report["ok"])
        self.assertEqual(report["events"], 1)
        self.assertEqual(len(report["errors"]), 2)
        self.assertIn(":2:", report["errors"][0])
        self.assertIn(":3:", report["errors"][1])


class EventLogCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "events.jsonl"

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(TOOL), *args],
            capture_output=True, text=True, encoding="utf-8", check=False)

    def test_append_cli_redacts_and_validate_json(self):
        event = base_event(event="run_start", password="cli-secret-1",
                           error="mail " + fake_email("cli", "example.com"))
        result = self.run_cli("append", str(self.path), "--event", json.dumps(event))
        self.assertEqual(result.returncode, 0, result.stderr)
        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn("cli-secret-1", raw)
        self.assertNotIn(fake_email("cli", "example.com"), raw)
        stored = json.loads(result.stdout)
        self.assertEqual(stored["password"], "[REDACTED]")
        validate = self.run_cli("validate", str(self.path), "--json")
        self.assertEqual(validate.returncode, 0, validate.stderr)
        report = json.loads(validate.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["events"], 1)
        self.assertEqual(report["errors"], [])

    def test_append_cli_rejects_bad_json_and_invalid_event(self):
        bad_json = self.run_cli("append", str(self.path), "--event", "{bad")
        self.assertEqual(bad_json.returncode, 2)
        self.assertFalse(self.path.exists())
        bad_event = self.run_cli(
            "append", str(self.path), "--event", json.dumps(base_event(status="done")))
        self.assertEqual(bad_event.returncode, 1)
        self.assertIn("status", bad_event.stderr)
        self.assertFalse(self.path.exists())

    def test_validate_cli_reports_line_number_and_missing_file(self):
        self.path.write_text(
            json.dumps(base_event()) + "\n{not json\n", encoding="utf-8")
        result = self.run_cli("validate", str(self.path), "--json")
        self.assertEqual(result.returncode, 1)
        report = json.loads(result.stdout)
        self.assertFalse(report["ok"])
        self.assertEqual(report["events"], 1)
        self.assertTrue(any(":2:" in message for message in report["errors"]))
        missing = self.run_cli("validate", str(self.path.with_name("missing.jsonl")), "--json")
        self.assertEqual(missing.returncode, 2)

    def test_validate_cli_human_output(self):
        event_log.append_event(self.path, base_event())
        result = self.run_cli("validate", str(self.path))
        self.assertEqual(result.returncode, 0)
        self.assertIn("events=1", result.stdout)
        self.assertIn("errors=0", result.stdout)

    def test_show_cli_json_limit_and_human(self):
        for index in range(1, 4):
            event_log.append_event(
                self.path, base_event(event="step", step=f"s{index}", run_id=f"run-{index}"))
        all_events = self.run_cli("show", str(self.path), "--json")
        self.assertEqual(all_events.returncode, 0, all_events.stderr)
        self.assertEqual(
            [item["run_id"] for item in json.loads(all_events.stdout)],
            ["run-1", "run-2", "run-3"])
        tail = self.run_cli("show", str(self.path), "--limit", "2", "--json")
        self.assertEqual(tail.returncode, 0, tail.stderr)
        self.assertEqual(
            [item["run_id"] for item in json.loads(tail.stdout)], ["run-2", "run-3"])
        human = self.run_cli("show", str(self.path), "--limit", "1")
        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertIn("run-3", human.stdout)
        self.assertIn("step=s3", human.stdout)

    def test_show_cli_errors(self):
        self.path.write_text(
            json.dumps(base_event()) + "\nbroken\n", encoding="utf-8")
        broken = self.run_cli("show", str(self.path), "--limit", "5")
        self.assertEqual(broken.returncode, 1)
        self.assertIn(":2:", broken.stderr)
        self.assertEqual(
            self.run_cli("show", str(self.path), "--limit", "0").returncode, 2)
        self.assertEqual(
            self.run_cli("show", str(self.path.with_name("missing.jsonl"))).returncode, 2)
        self.assertEqual(self.run_cli().returncode, 2)


if __name__ == "__main__":
    unittest.main()
