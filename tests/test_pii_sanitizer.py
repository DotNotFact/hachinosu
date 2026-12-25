import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
TOOL = TOOLS / "pii_sanitizer.py"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import event_log
import pii_sanitizer

WIN_USERS = "C:" + "\\" + "Users"
EMAIL = "alice" + "@" + "example.com"
PHONE = "+7 (999) 123-45-67"
TOKEN_GH = "ghp_ABC123secret"
TOKEN_PAT = "github_pat_XYZ789"
TOKEN_SK = "sk-live-123"
TOKEN_BEARER = "tok.en-1"


class SanitizeTextTest(unittest.TestCase):
    def test_redacts_all_pii_types_and_keeps_token_counters(self):
        text = (
            "mail " + EMAIL + " phone " + PHONE
            + " path " + WIN_USERS + "\\Alice\\project\\file.txt"
            + " tokens " + TOKEN_GH + " " + TOKEN_PAT + " " + TOKEN_SK
            + " Authorization: Bearer " + TOKEN_BEARER
            + " password=hunter2"
            + " tokens_in=12345 tokens_out=678 cache_read_tokens=90 cache_write_tokens=12"
        )
        clean = pii_sanitizer.sanitize_text(text)
        for secret in (EMAIL, PHONE, "Alice", TOKEN_GH, TOKEN_PAT, TOKEN_SK,
                        TOKEN_BEARER, "hunter2"):
            self.assertNotIn(secret, clean)
        self.assertIn(WIN_USERS + "\\<redacted>\\project\\file.txt", clean)
        self.assertIn("Bearer [REDACTED]", clean)
        self.assertIn("password=[REDACTED]", clean)
        self.assertIn("tokens_in=12345 tokens_out=678 cache_read_tokens=90 cache_write_tokens=12", clean)

    def test_redacts_phone_formats(self):
        for phone in (
            "+7 (999) 123-45-67",
            "+7 999 123 45 67",
            "8-999-123-45-67",
            "(999) 123-4567",
            "+1-555-123-4567",
            "89991234567",
        ):
            with self.subTest(phone=phone):
                clean = pii_sanitizer.sanitize_text("звонить " + phone + " срочно")
                self.assertEqual(clean, "звонить [REDACTED] срочно")

    def test_keeps_non_pii_numbers_dates_paths_and_versions(self):
        samples = [
            "2026-12-25T12:00:00Z",
            "2026-12-25 12:00:00",
            "C:\\Windows\\System32\\drivers\\etc\\hosts",
            "D:\\hachinosu\\tools\\checkpoint.py",
            "v1.2.3.4",
            "127.0.0.1",
            "seq=42 id=1234567890",
            "tokens_in=12345 tokens_out=678 cache_read_tokens=90 cache_write_tokens=12",
            "a" * 64,
            "",
        ]
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertEqual(pii_sanitizer.sanitize_text(sample), sample)
                self.assertFalse(pii_sanitizer.has_pii(sample))

    def test_redacts_inline_passwords_and_quoted_json(self):
        text = ('password=hunter2 api_key=key123 "client_secret": "s3cr3t" '
                'Authorization: Basic dXNlcjpwYXNz')
        clean = pii_sanitizer.sanitize_text(text)
        for secret in ("hunter2", "key123", "s3cr3t", "dXNlcjpwYXNz"):
            self.assertNotIn(secret, clean)
        self.assertIn('"client_secret": "[REDACTED]"', clean)
        self.assertIn("Authorization: Basic [REDACTED]", clean)

    def test_ipv4_redaction_is_opt_in(self):
        text = "host 10.0.0.7 and 192.168.1.10"
        self.assertEqual(pii_sanitizer.sanitize_text(text), text)
        self.assertEqual(pii_sanitizer.sanitize_text(text, redact_ips=True),
                         "host [REDACTED] and [REDACTED]")
        self.assertFalse(pii_sanitizer.has_pii(text))
        self.assertTrue(pii_sanitizer.has_pii(text, redact_ips=True))

    def test_non_strings_do_not_break(self):
        for value in (None, True, False, 0, 1, 1.5, ["a"]):
            self.assertEqual(pii_sanitizer.sanitize_text(value), value)
            self.assertFalse(pii_sanitizer.has_pii(value))


class SanitizeDataTest(unittest.TestCase):
    def test_sanitize_data_is_recursive_and_non_mutating(self):
        payload = {
            "run_id": "r1",
            "tokens_in": 10,
            "tokens_out": 2,
            "cache_read_tokens": 5,
            "cache_write_tokens": 1,
            "api_key": "key-value-1",
            "password": "pass-value-2",
            "nested": [
                {"note": "mail " + EMAIL + " tel " + PHONE},
                {"secret": "secret-value-3", "count": 7, "ok": True, "nothing": None},
                ("tuple " + TOKEN_GH, 2),
            ],
            "path": WIN_USERS + "\\Alice\\x.txt",
        }
        snapshot = copy.deepcopy(payload)
        clean = pii_sanitizer.sanitize_data(payload)
        self.assertEqual(payload, snapshot)
        self.assertEqual(clean["api_key"], "[REDACTED]")
        self.assertEqual(clean["password"], "[REDACTED]")
        self.assertEqual(clean["tokens_in"], 10)
        self.assertEqual(clean["tokens_out"], 2)
        self.assertEqual(clean["cache_read_tokens"], 5)
        self.assertEqual(clean["cache_write_tokens"], 1)
        self.assertEqual(clean["run_id"], "r1")
        self.assertEqual(clean["nested"][0]["note"], "mail [REDACTED] tel [REDACTED]")
        self.assertEqual(clean["nested"][1]["secret"], "[REDACTED]")
        self.assertEqual(clean["nested"][1]["count"], 7)
        self.assertIs(clean["nested"][1]["ok"], True)
        self.assertIsNone(clean["nested"][1]["nothing"])
        self.assertIsInstance(clean["nested"][2], tuple)
        self.assertEqual(clean["nested"][2], ("tuple [REDACTED]", 2))
        self.assertEqual(clean["path"], WIN_USERS + "\\<redacted>\\x.txt")
        self.assertNotIn("Alice", json.dumps(clean))
        for secret in ("key-value-1", "pass-value-2", "secret-value-3",
                        EMAIL, PHONE, TOKEN_GH):
            self.assertNotIn(secret, json.dumps(clean))

    def test_singular_token_counters_are_protected(self):
        # SENSITIVE_PARTS ловит "_token"-окончания; singular-счётчики должны
        # быть в protect-списке наравне с множественным числом (№127, P2).
        data = {"input_token": 12, "output_token": 34, "token_in": 5,
                "token_out": 7, "cache_read_token": 1, "cache_write_token": 2}
        self.assertEqual(pii_sanitizer.sanitize_data(data), data)
        self.assertFalse(pii_sanitizer.has_pii(data))

    def test_colliding_sanitized_keys_do_not_lose_values(self):
        # Два пути с разными юзерами после редакции дают одинаковый ключ:
        # значения не должны затираться молча (№127, P2).
        data = {WIN_USERS + "\\Alice\\repo": 1, WIN_USERS + "\\Bob\\repo": 2}
        clean = pii_sanitizer.sanitize_data(data)
        self.assertEqual(len(clean), 2)
        self.assertEqual(sorted(clean.values()), [1, 2])
        keys = sorted(clean)
        self.assertNotEqual(keys[0], keys[1])
        self.assertNotIn("Alice", json.dumps(clean))
        self.assertNotIn("Bob", json.dumps(clean))
        self.assertFalse(pii_sanitizer.has_pii(clean))

    def test_sanitize_messages_redacts_content_and_tool_output_without_mutation(self):
        messages = [
            {"role": "system", "content": "system prompt"},
            {"role": "user", "content": "mail " + EMAIL + " phone " + PHONE},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "call-1",
                    "name": "read",
                    "arguments": {"path": WIN_USERS + "\\Alice\\x.txt"},
                }],
            },
            {
                "role": "tool",
                "tool_call_id": "call-1",
                "content": "password=hunter2 file " + WIN_USERS + "\\Alice\\x.txt",
            },
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "token=" + TOKEN_GH}],
            },
        ]
        snapshot = copy.deepcopy(messages)
        clean = pii_sanitizer.sanitize_messages(messages)
        self.assertEqual(messages, snapshot)
        self.assertIsNot(clean, messages)
        self.assertIsNot(clean[1], messages[1])
        text = json.dumps(clean, ensure_ascii=False)
        for secret in (EMAIL, PHONE, "Alice", "hunter2", TOKEN_GH):
            self.assertNotIn(secret, text)
        self.assertIn("[REDACTED]", text)
        self.assertIn("<redacted>", text)
        self.assertEqual(clean[0], {"role": "system", "content": "system prompt"})
        self.assertEqual(clean[1]["content"], "mail [REDACTED] phone [REDACTED]")
        self.assertEqual(clean[2]["tool_calls"][0]["id"], "call-1")
        self.assertEqual(clean[3]["role"], "tool")
        self.assertEqual(clean[3]["tool_call_id"], "call-1")
        self.assertEqual(clean[3]["content"], "password=[REDACTED] file " + WIN_USERS + "\\<redacted>\\x.txt")
        self.assertEqual(clean[4]["content"][0]["text"], "token=[REDACTED]")

    def test_sanitize_messages_rejects_non_list(self):
        for bad in (None, "text", {}, 1):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    pii_sanitizer.sanitize_messages(bad)


class HasPiiTest(unittest.TestCase):
    def test_has_pii_detects_text_and_structures(self):
        for sample in (
            "mail " + EMAIL,
            "phone " + PHONE,
            WIN_USERS + "\\Alice\\x",
            "key " + TOKEN_GH,
            "key " + TOKEN_PAT,
            "key " + TOKEN_SK,
            "Bearer " + TOKEN_BEARER,
            "password=hunter2",
            '{"password": "hunter2"}',
        ):
            with self.subTest(sample=sample):
                self.assertTrue(pii_sanitizer.has_pii(sample))
        self.assertTrue(pii_sanitizer.has_pii({"nested": [{"note": EMAIL}]}))
        self.assertTrue(pii_sanitizer.has_pii({"password": "anything"}))
        self.assertTrue(pii_sanitizer.has_pii({"password": "[REDACTED]"}))
        self.assertFalse(pii_sanitizer.has_pii({
            "tokens_in": 10, "tokens_out": 2,
            "cache_read_tokens": 5, "cache_write_tokens": 1,
            "run_id": "r1", "path": "D:\\hachinosu\\tools\\checkpoint.py",
        }))
        self.assertFalse(pii_sanitizer.has_pii({"nested": [1, None, True]}))


class EventLogIntegrationTest(unittest.TestCase):
    def test_event_log_delegates_to_pii_sanitizer(self):
        text = "phone " + PHONE + " path " + WIN_USERS + "\\Alice\\x"
        self.assertEqual(event_log.redact(text), pii_sanitizer.sanitize_text(text))
        payload = {
            "tokens_in": 10,
            "tokens_out": 2,
            "cache_read_tokens": 5,
            "cache_write_tokens": 1,
            "password": "hunter2",
            "note": self.test_event_log_delegates_to_pii_sanitizer.__name__ + " " + PHONE,
        }
        clean = event_log.redact(payload)
        self.assertEqual(clean["password"], "[REDACTED]")
        self.assertEqual(clean["tokens_in"], 10)
        self.assertEqual(clean["tokens_out"], 2)
        self.assertEqual(clean["cache_read_tokens"], 5)
        self.assertEqual(clean["cache_write_tokens"], 1)
        self.assertNotIn(PHONE, clean["note"])

    def test_append_event_redacts_phone_password_and_keeps_counters(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            event = {
                "ts": "2026-12-25T12:00:00Z",
                "event": "step",
                "run_id": "run-1",
                "status": "ok",
                "tokens_in": 100,
                "tokens_out": 20,
                "cache_read_tokens": 5,
                "cache_write_tokens": 1,
                "error": "phone " + PHONE + " password=hunter2",
            }
            stored = event_log.append_event(path, event)
            raw = path.read_text(encoding="utf-8")
            self.assertNotIn(PHONE, raw)
            self.assertNotIn("hunter2", raw)
            self.assertIn("[REDACTED]", raw)
            self.assertEqual(stored["tokens_in"], 100)
            self.assertEqual(stored["tokens_out"], 20)
            self.assertEqual(stored["cache_read_tokens"], 5)
            self.assertEqual(stored["cache_write_tokens"], 1)


class PiiSanitizerCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def run_cli(self, *args, input_text=None):
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(TOOL), *args],
            input=input_text, capture_output=True, text=True, encoding="utf-8",
        )

    def test_default_prints_sanitized_text_exit_0(self):
        path = self.dir / "note.txt"
        path.write_text(
            "mail " + EMAIL + " tel " + PHONE + " path " + WIN_USERS
            + "\\Alice\\x tokens_in=10 tokens_out=2", encoding="utf-8")
        result = self.run_cli(str(path))
        self.assertEqual(result.returncode, 0, result.stderr)
        for secret in (EMAIL, PHONE, "Alice"):
            self.assertNotIn(secret, result.stdout)
        self.assertIn("[REDACTED]", result.stdout)
        self.assertIn("<redacted>", result.stdout)
        self.assertIn("tokens_in=10 tokens_out=2", result.stdout)
        self.assertEqual(result.stderr, "")

    def test_json_report(self):
        path = self.dir / "note.txt"
        path.write_text("mail " + EMAIL, encoding="utf-8")
        result = self.run_cli(str(path), "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["changed"])
        self.assertTrue(report["has_pii"])
        self.assertNotIn(EMAIL, result.stdout)
        self.assertEqual(report["text"], "mail [REDACTED]")

    def test_check_mode_exit_codes_and_no_secret_output(self):
        dirty = self.dir / "dirty.txt"
        dirty.write_text("phone " + PHONE, encoding="utf-8")
        clean = self.dir / "clean.txt"
        clean.write_text("tokens_in=10 tokens_out=2", encoding="utf-8")
        found = self.run_cli(str(dirty), "--check")
        self.assertEqual(found.returncode, 1)
        self.assertIn("PII found", found.stdout)
        self.assertNotIn(PHONE, found.stdout + found.stderr)
        ok = self.run_cli(str(clean), "--check")
        self.assertEqual(ok.returncode, 0)
        self.assertIn("clean", ok.stdout)
        found_json = self.run_cli(str(dirty), "--check", "--json")
        self.assertEqual(found_json.returncode, 1)
        report = json.loads(found_json.stdout)
        self.assertTrue(report["changed"])
        self.assertNotIn(PHONE, found_json.stdout)
        self.assertNotIn("text", report)

    def test_stdin_dash(self):
        dirty = self.run_cli("-", input_text="x " + EMAIL + " y")
        self.assertEqual(dirty.returncode, 0, dirty.stderr)
        self.assertEqual(dirty.stdout.strip(), "x [REDACTED] y")
        check_dirty = self.run_cli("-", "--check", input_text="x " + EMAIL)
        self.assertEqual(check_dirty.returncode, 1)
        self.assertNotIn(EMAIL, check_dirty.stdout)
        check_clean = self.run_cli("-", "--check", input_text="tokens_in=10")
        self.assertEqual(check_clean.returncode, 0)

    def test_input_errors_exit_2(self):
        missing = self.run_cli(str(self.dir / "missing.txt"))
        self.assertEqual(missing.returncode, 2)
        self.assertIn("error:", missing.stderr)
        no_args = self.run_cli()
        self.assertEqual(no_args.returncode, 2)
        broken = self.dir / "broken.bin"
        broken.write_bytes(b"\xff\xfe\x00")
        invalid = self.run_cli(str(broken))
        self.assertEqual(invalid.returncode, 2)
        self.assertIn("error:", invalid.stderr)

    def test_redact_ips_flag(self):
        path = self.dir / "host.txt"
        path.write_text("host 10.0.0.7", encoding="utf-8")
        plain = self.run_cli(str(path))
        self.assertEqual(plain.returncode, 0)
        self.assertEqual(plain.stdout, "host 10.0.0.7")
        masked = self.run_cli(str(path), "--redact-ips")
        self.assertEqual(masked.returncode, 0)
        self.assertEqual(masked.stdout, "host [REDACTED]")


if __name__ == "__main__":
    unittest.main()
