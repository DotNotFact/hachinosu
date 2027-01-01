import contextlib
import io
import json
import socket
import ssl
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import model_registry

MODELS_DEV = {
    "openrouter": {"id": "openrouter", "models": {"a": {}, "b": {}}},
    "basalt": {"id": "basalt", "models": {"mistral5": {}}},
}
OPENROUTER = {"data": [
    {"id": "z-ai/glm-5.3:free", "pricing": {"prompt": "0", "completion": "0", "request": "0"}},
    {"id": "acme/paid", "pricing": {"prompt": "0.0001", "completion": "0.0002"}},
    {"id": "google/lyria-4", "pricing": {"prompt": "0", "completion": "0", "request": "0.0001"}},
]}
BASALT = {"data": [
    {"id": "mistral5", "status": {"value": "loaded"}, "context_length": 262144},
    {"id": "qwen4-35b-a3b", "status": {"value": "unloaded"}, "context_length": 524288},
]}


class ModelRegistryTests(unittest.TestCase):
    def test_fetch_json_retries_429_with_delay_or_http_date(self):
        now = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
        future = format_datetime(now + timedelta(seconds=10), usegmt=True)
        for header in ("3", future, "invalid"):
            with self.subTest(header=header):
                discarded = io.BytesIO(b"rate limited")
                limited = urllib.error.HTTPError(model_registry.MODELS_DEV_URL, 429, "limited",
                                                 {"Retry-After": header}, discarded)
                reply = io.BytesIO(json.dumps(MODELS_DEV).encode())
                with mock.patch.object(model_registry.urllib.request, "urlopen",
                                       side_effect=[limited, reply]) as open_url, \
                        mock.patch.object(model_registry.provider_retry, "datetime") as clock, \
                        mock.patch("time.sleep") as sleep:
                    clock.now.return_value = now
                    self.assertEqual(model_registry.fetch_json(model_registry.MODELS_DEV_URL), MODELS_DEV)
                self.assertEqual(open_url.call_count, 2)
                self.assertEqual(open_url.call_args.args[0].get_method(), "GET")
                self.assertTrue(discarded.closed)
                self.assertTrue(reply.closed)
                sleep.assert_called_once_with({"3": 3, future: 10, "invalid": 2}[header])

    def test_fetch_json_bounds_attempts_for_transient_network_failures(self):
        errors = [urllib.error.URLError(TimeoutError("read timeout")),
                  urllib.error.URLError(socket.gaierror(socket.EAI_AGAIN, "try again")),
                  ConnectionResetError("connection reset"),
                  urllib.error.URLError(ConnectionRefusedError("connection refused"))]
        with mock.patch.object(model_registry.urllib.request, "urlopen", side_effect=errors) as open_url, \
                mock.patch("time.sleep") as sleep:
            with self.assertRaises(urllib.error.URLError) as caught:
                model_registry.fetch_json(model_registry.MODELS_DEV_URL, timeout=100)
        self.assertIs(caught.exception, errors[-1])
        self.assertEqual(open_url.call_count, 4)
        self.assertEqual(sleep.call_args_list, [mock.call(2), mock.call(8), mock.call(30)])

    def test_fetch_json_passes_only_remaining_timeout_after_wait(self):
        busy = urllib.error.HTTPError("", 503, "busy", {"Retry-After": "2"}, None)
        reply = io.BytesIO(b"{}")
        with mock.patch.object(model_registry.urllib.request, "urlopen", side_effect=[busy, reply]) as open_url, \
                mock.patch("time.monotonic", side_effect=[100, 103, 105]), \
                mock.patch("time.sleep") as sleep:
            self.assertEqual(model_registry.fetch_json(model_registry.MODELS_DEV_URL, timeout=10), {})
        self.assertEqual([call.kwargs["timeout"] for call in open_url.call_args_list], [10, 5])
        sleep.assert_called_once_with(2)

    def test_fetch_json_does_not_retry_permanent_errors_or_over_budget_delay(self):
        for error, timeout in (
            (urllib.error.HTTPError("", 401, "auth required", {}, None), 30),
            (urllib.error.HTTPError("", 429, "limited", {"Retry-After": "9" * 5000}, None), 30),
            (urllib.error.HTTPError("", 429, "limited", {"Retry-After": "5"}, None), 4),
            (urllib.error.URLError(ssl.SSLError("TLS failed")), 30),
            (urllib.error.URLError(socket.gaierror(socket.EAI_NONAME, "unknown host")), 30),
        ):
            with self.subTest(error=type(error).__name__, timeout=timeout):
                with mock.patch.object(model_registry.urllib.request, "urlopen", side_effect=error) as open_url, \
                        mock.patch("time.sleep") as sleep:
                    with self.assertRaises(urllib.error.URLError) as caught:
                        model_registry.fetch_json(model_registry.MODELS_DEV_URL, timeout=timeout)
                self.assertIs(caught.exception, error)
                open_url.assert_called_once()
                sleep.assert_not_called()

    def test_fetch_json_does_not_retry_invalid_json(self):
        with mock.patch.object(model_registry.urllib.request, "urlopen",
                               return_value=io.BytesIO(b"not JSON")) as open_url, \
                mock.patch("time.sleep") as sleep:
            with self.assertRaises(json.JSONDecodeError):
                model_registry.fetch_json(model_registry.MODELS_DEV_URL)
        open_url.assert_called_once()
        sleep.assert_not_called()

    def test_free_filter_requires_all_zero_pricing(self):
        rows = OPENROUTER["data"]
        self.assertTrue(model_registry.is_free_openrouter(rows[0]))
        self.assertFalse(model_registry.is_free_openrouter(rows[1]))
        self.assertFalse(model_registry.is_free_openrouter(rows[2]))
        self.assertFalse(model_registry.is_free_openrouter({"id": "no-pricing"}))
        parsed = model_registry.parse_openrouter(OPENROUTER)
        self.assertEqual(parsed, {"total": 3, "free": ["z-ai/glm-5.3:free"]})

    def test_zero_accepts_only_real_numbers_and_numeric_strings(self):
        for value in (0, 0.0, "0", "0.0", " 0.00 "):
            self.assertTrue(model_registry._zero(value), repr(value))
        for value in (None, "", "  ", False, True, [], {}, "abc", 0.5, 1, "1"):
            self.assertFalse(model_registry._zero(value), repr(value))

    def test_free_filter_rejects_null_and_empty_prices(self):
        rows = [
            {"id": "null-prices", "pricing": {"prompt": None, "completion": None}},
            {"id": "empty-prices", "pricing": {"prompt": "", "completion": ""}},
            {"id": "blank-prices", "pricing": {"prompt": "  ", "completion": "0"}},
            {"id": "false-prices", "pricing": {"prompt": False, "completion": "0"}},
            {"id": "list-prices", "pricing": {"prompt": [], "completion": "0"}},
            {"id": "zero-prices", "pricing": {"prompt": 0, "completion": 0.0}},
        ]
        for row in rows[:-1]:
            self.assertFalse(model_registry.is_free_openrouter(row), row["id"])
        self.assertTrue(model_registry.is_free_openrouter(rows[-1]))
        parsed = model_registry.parse_openrouter({"data": rows})
        self.assertEqual(parsed, {"total": len(rows), "free": ["zero-prices"]})

    def test_parse_models_dev_and_basalt(self):
        self.assertEqual(model_registry.parse_models_dev(MODELS_DEV), {"providers": 2, "models": 3})
        parsed = model_registry.parse_basalt(BASALT)
        self.assertEqual(parsed, [
            {"id": "mistral5", "loaded": True, "context": 262144},
            {"id": "qwen4-35b-a3b", "loaded": False, "context": 524288},
        ])

    def test_update_registry_writes_snapshot(self):
        def fetcher(url):
            return {
                model_registry.MODELS_DEV_URL: MODELS_DEV,
                model_registry.OPENROUTER_URL: OPENROUTER,
                model_registry.BASALT_URL: BASALT,
            }[url]

        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            registry = model_registry.update_registry(root, fetcher=fetcher)
            saved = json.loads((root / "state" / "models" / "registry.json").read_text(encoding="utf-8"))
            snapshot = model_registry.registry_snapshot(root)
        self.assertEqual(saved, registry)
        self.assertEqual(saved["policy"], {"free_only": True, "paid_calls": 0})
        self.assertEqual(saved["sources"]["models_dev"]["status"], "ok")
        self.assertEqual(saved["openrouter_free"], ["z-ai/glm-5.3:free"])
        self.assertEqual(saved["openrouter_total"], 3)
        self.assertEqual(snapshot, {
            "status": "present", "fetched_at": registry["fetched_at"],
            "models_dev_models": 3, "openrouter_free": 1, "basalt_loaded": ["mistral5"],
        })

    def test_update_registry_isolates_failed_source(self):
        def fetcher(url):
            if url == model_registry.OPENROUTER_URL:
                raise OSError("offline")
            return MODELS_DEV if url == model_registry.MODELS_DEV_URL else BASALT

        with tempfile.TemporaryDirectory() as work:
            registry = model_registry.update_registry(Path(work), fetcher=fetcher)
        self.assertEqual(registry["sources"]["openrouter"]["status"], "unavailable")
        self.assertEqual(registry["sources"]["openrouter"]["error"], "OSError")
        self.assertEqual(registry["sources"]["models_dev"]["status"], "ok")
        self.assertEqual(registry["openrouter_free"], [])

    def test_update_registry_all_sources_unavailable_keeps_previous_file(self):
        def offline(url):
            raise OSError("offline")

        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            path = root / "state" / "models" / "registry.json"
            path.parent.mkdir(parents=True)
            previous = {"schema": 1, "preserved": True}
            path.write_text(json.dumps(previous), encoding="utf-8")
            with self.assertRaises(RuntimeError) as caught:
                model_registry.update_registry(root, fetcher=offline)
            self.assertIn("unavailable", str(caught.exception))
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), previous)

    def test_cli_update_all_sources_unavailable_exits_nonzero_and_keeps_file(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            path = root / "state" / "models" / "registry.json"
            path.parent.mkdir(parents=True)
            previous = {"schema": 1, "preserved": True}
            path.write_text(json.dumps(previous), encoding="utf-8")
            err = io.StringIO()
            with mock.patch.object(model_registry, "fetch_json",
                                   side_effect=OSError("offline")):
                with contextlib.redirect_stderr(err):
                    code = model_registry.main(["update", "--root", str(root)])
            self.assertEqual(code, 2)
            self.assertIn("unavailable", err.getvalue())
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), previous)

    def test_registry_snapshot_missing_and_invalid(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            self.assertEqual(model_registry.registry_snapshot(root)["status"], "missing")
            path = root / "state" / "models" / "registry.json"
            path.parent.mkdir(parents=True)
            path.write_text("not json", encoding="utf-8")
            self.assertEqual(model_registry.registry_snapshot(root)["status"], "invalid")
            path.write_text("[]", encoding="utf-8")
            self.assertEqual(model_registry.registry_snapshot(root)["status"], "invalid")


if __name__ == "__main__":
    unittest.main()
