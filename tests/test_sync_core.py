import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "sync_core.py"
sys.path.insert(0, str(ROOT / "tools"))
import sync_core


def sample_item(url="https://example.com/a", title="Example A",
                 content="Hello world", **extra):
    item = {"url": url, "title": title, "content": content, "source": "feed"}
    item.update(extra)
    return item


class SyncCoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "state.db"

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(TOOL), *args],
            capture_output=True, text=True, encoding="utf-8", check=False,
            cwd=str(ROOT))

    def insert_item(self, item=None):
        sync_core.init_db(self.db)
        conn = sync_core.connect(self.db)
        try:
            sync_core.collect_items(conn, [item or sample_item()])
            return conn.execute("SELECT id FROM items").fetchone()["id"]
        finally:
            conn.close()

    def test_init_creates_tables_trigger_and_pragmas(self):
        result = sync_core.init_db(self.db)
        self.assertEqual(result["user_version"], 1)
        self.assertEqual(set(result["tables"]),
                         {"items", "source_cursor", "tasks", "attempts"})
        self.assertEqual(sync_core.init_db(self.db), result)
        conn = sqlite3.connect(self.db)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
            objects = {row[0]: row[1] for row in conn.execute(
                "SELECT name, type FROM sqlite_master")}
            trigger_sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' "
                "AND name='items_status_guard'").fetchone()[0]
            trigger_count = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' "
                "AND name='items_status_guard'").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(version, 1)
        self.assertEqual(journal.lower(), "wal")
        self.assertEqual(objects.get("items"), "table")
        self.assertEqual(objects.get("source_cursor"), "table")
        self.assertEqual(objects.get("tasks"), "table")
        self.assertEqual(objects.get("attempts"), "table")
        self.assertEqual(objects.get("idx_items_status"), "index")
        self.assertEqual(objects.get("items_status_guard"), "trigger")
        self.assertEqual(trigger_count, 1)
        self.assertIn("illegal status transition", trigger_sql)
        conn = sync_core.connect(self.db)
        try:
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        finally:
            conn.close()

    def test_url_hash_normalizes_tracking_and_fragment(self):
        raw = ("HTTPS://Example.COM:443/path/?utm_source=news&b=2&fbclid=abc&"
               "gclid=def&a=1&utm_medium=social#section")
        normalized = sync_core.normalize_url(raw)
        self.assertEqual(normalized, "https://example.com/path/?a=1&b=2")
        self.assertEqual(sync_core.url_hash(raw), sync_core.url_hash(
            "https://example.com/path/?a=1&b=2&gclid=zzz#other"))
        self.assertEqual(len(sync_core.url_hash(raw)), 64)
        self.assertEqual(
            sync_core.normalize_url("http://example.com:80"),
            "http://example.com/")
        self.assertNotEqual(
            sync_core.url_hash("https://example.com/a?page=1"),
            sync_core.url_hash("https://example.com/a?page=2"))
        for bad in ("", "not a url", "ftp://example.com/a", "https:///missing-host"):
            with self.assertRaises(ValueError):
                sync_core.normalize_url(bad)

    def test_content_sha256_uses_normalized_content(self):
        self.assertEqual(
            sync_core.content_sha256("line one  \r\nline two\t\r\n"),
            sync_core.content_sha256("line one\nline two"))
        self.assertEqual(
            sync_core.content_sha256("abc"),
            hashlib.sha256(b"abc").hexdigest())

    def test_repeated_collect_does_not_duplicate(self):
        sync_core.init_db(self.db)
        conn = sync_core.connect(self.db)
        try:
            first = sync_core.collect_items(conn, [sample_item()])
            self.assertEqual(first, {"inserted": 1, "updated": 0, "unchanged": 0})
            duplicate = sample_item(
                url="https://example.com/a?utm_source=rss&fbclid=x#frag")
            second = sync_core.collect_items(conn, [duplicate])
            self.assertEqual(second, {"inserted": 0, "updated": 0, "unchanged": 1})
            total = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
            self.assertEqual(total, 1)
            row = conn.execute(
                "SELECT url, url_hash, content_sha256 FROM items").fetchone()
            self.assertEqual(row["url"], "https://example.com/a")
            self.assertEqual(row["url_hash"], sync_core.url_hash("https://example.com/a"))
            self.assertEqual(row["content_sha256"], sync_core.content_sha256("Hello world"))
        finally:
            conn.close()

    def test_changed_content_updates_without_resetting_status(self):
        item_id = self.insert_item()
        conn = sync_core.connect(self.db)
        try:
            sync_core.set_status(conn, item_id, "triaged")
            changed = sample_item(
                content="Hello world\r\nsecond line  ", summary="fresh summary")
            counts = sync_core.collect_items(conn, [changed])
            self.assertEqual(counts, {"inserted": 0, "updated": 1, "unchanged": 0})
            row = conn.execute(
                "SELECT status, content_sha256, summary FROM items WHERE id = ?",
                (item_id,)).fetchone()
            self.assertEqual(row["status"], "triaged")
            self.assertEqual(row["content_sha256"],
                             sync_core.content_sha256("Hello world\nsecond line"))
            self.assertEqual(row["summary"], "fresh summary")
        finally:
            conn.close()

    def test_forbidden_transition_rejected_in_sql_and_python(self):
        item_id = self.insert_item()
        conn = sync_core.connect(self.db)
        try:
            with self.assertRaises(sync_core.IllegalStatusTransition) as ctx:
                sync_core.set_status(conn, item_id, "applied")
            self.assertIn("new -> applied", str(ctx.exception))
            with self.assertRaises(sync_core.IllegalStatusTransition):
                sync_core.set_status(conn, item_id, "draft_created")
            with self.assertRaises(sqlite3.IntegrityError) as sql_ctx:
                conn.execute("UPDATE items SET status = 'applied' WHERE id = ?",
                              (item_id,))
            self.assertIn("illegal status transition", str(sql_ctx.exception))
            conn.rollback()
            self.assertEqual(conn.execute(
                "SELECT status FROM items WHERE id = ?", (item_id,)).fetchone()[0],
                "new")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE items SET status = 'draft_created' WHERE id = ?",
                              (item_id,))
            conn.rollback()
            sync_core.set_status(conn, item_id, "triaged")
            sync_core.set_status(conn, item_id, "draft_created")
            sync_core.set_status(conn, item_id, "applied")
            with self.assertRaises(sync_core.IllegalStatusTransition):
                sync_core.set_status(conn, item_id, "ignored")
            with self.assertRaises(ValueError):
                sync_core.set_status(conn, item_id, "unknown")
            with self.assertRaises(ValueError):
                sync_core.set_status(conn, 999999, "triaged")
        finally:
            conn.close()

    def test_cursor_headers_and_success_reset(self):
        sync_core.init_db(self.db)
        conn = sync_core.connect(self.db)
        try:
            self.assertIsNone(sync_core.get_cursor(conn, "feed"))
            self.assertEqual(sync_core.cursor_headers(conn, "feed"), {})
            cursor = sync_core.record_success(
                conn, "feed", etag='"v1"',
                last_modified="Mon, 01 Jan 2026 00:00:00 GMT",
                now="2026-01-01T00:00:00Z")
            self.assertEqual(cursor["etag"], '"v1"')
            self.assertEqual(cursor["last_modified"], "Mon, 01 Jan 2026 00:00:00 GMT")
            self.assertEqual(cursor["last_ok_at"], "2026-01-01T00:00:00Z")
            self.assertEqual(cursor["fail_count"], 0)
            self.assertIsNone(cursor["retry_after"])
            self.assertEqual(sync_core.cursor_headers(conn, "feed"), {
                "If-None-Match": '"v1"',
                "If-Modified-Since": "Mon, 01 Jan 2026 00:00:00 GMT",
            })
            updated = sync_core.record_success(
                conn, "feed", now="2026-01-02T00:00:00Z")
            self.assertEqual(updated["etag"], '"v1"')
            self.assertEqual(updated["last_modified"],
                             "Mon, 01 Jan 2026 00:00:00 GMT")
            self.assertEqual(updated["last_ok_at"], "2026-01-02T00:00:00Z")
        finally:
            conn.close()

    def test_backoff_exponential_and_429_retry_after(self):
        sync_core.init_db(self.db)
        conn = sync_core.connect(self.db)
        try:
            cursor = sync_core.record_failure(
                conn, "rss", status=429, retry_after="120",
                now="2026-01-01T00:00:00Z")
            self.assertEqual(cursor["fail_count"], 1)
            self.assertEqual(cursor["retry_after"], "2026-01-01T00:02:00Z")
            state = sync_core.backoff_state(
                conn, "rss", now="2026-01-01T00:01:00Z")
            self.assertTrue(state["blocked"])
            self.assertEqual(state["remaining_seconds"], 60)
            state = sync_core.backoff_state(
                conn, "rss", now="2026-01-01T00:02:00Z")
            self.assertFalse(state["blocked"])
            self.assertEqual(state["remaining_seconds"], 0)

            first = sync_core.record_failure(
                conn, "blog", now="2026-01-01T00:00:00Z",
                base_delay=60, max_delay=300)
            self.assertEqual(first["fail_count"], 1)
            self.assertEqual(first["retry_after"], "2026-01-01T00:01:00Z")
            second = sync_core.record_failure(
                conn, "blog", now="2026-01-01T00:00:00Z",
                base_delay=60, max_delay=300)
            self.assertEqual(second["fail_count"], 2)
            self.assertEqual(second["retry_after"], "2026-01-01T00:02:00Z")
            third = sync_core.record_failure(
                conn, "blog", now="2026-01-01T00:00:00Z",
                base_delay=60, max_delay=300)
            self.assertEqual(third["fail_count"], 3)
            self.assertEqual(third["retry_after"], "2026-01-01T00:04:00Z")
            fourth = sync_core.record_failure(
                conn, "blog", now="2026-01-01T00:00:00Z",
                base_delay=60, max_delay=300)
            self.assertEqual(fourth["fail_count"], 4)
            self.assertEqual(fourth["retry_after"], "2026-01-01T00:05:00Z")

            http_date = sync_core.parse_retry_after(
                "Thu, 01 Jan 2026 00:05:00 GMT", now="2026-01-01T00:00:00Z")
            self.assertEqual(http_date.strftime(sync_core.ISO_FORMAT),
                             "2026-01-01T00:05:00Z")

            reset = sync_core.record_success(
                conn, "blog", now="2026-01-01T00:00:10Z")
            self.assertEqual(reset["fail_count"], 0)
            self.assertIsNone(reset["retry_after"])
            self.assertEqual(reset["last_ok_at"], "2026-01-01T00:00:10Z")
        finally:
            conn.close()

    def test_collect_with_fetcher_headers_304_429_and_backoff(self):
        sync_core.init_db(self.db)
        calls = []

        def fetcher(url, headers):
            calls.append((url, dict(headers)))
            if len(calls) == 1:
                return {
                    "status": 200,
                    "headers": {
                        "ETag": '"e1"',
                        "Last-Modified": "Mon, 01 Jan 2026 00:00:00 GMT",
                    },
                    "items": [sample_item()],
                }
            if len(calls) == 2:
                return {"status": 304, "headers": {}}
            if len(calls) == 3:
                return {"status": 429, "headers": {"Retry-After": "90"}}
            return {"status": 200, "headers": {"ETag": '"e2"'},
                    "items": [sample_item(content="changed")]}

        first = sync_core.collect(
            self.db, "feed", fetcher=fetcher, url="https://feed.example/rss",
            now="2026-01-01T00:00:00Z")
        self.assertEqual(first["status"], "ok")
        self.assertEqual(first["calls"], 1)
        self.assertEqual(first["inserted"], 1)
        self.assertEqual(first["etag"], '"e1"')
        self.assertEqual(first["fail_count"], 0)
        self.assertEqual(calls[0][1], {})

        second = sync_core.collect(
            self.db, "feed", fetcher=fetcher, url="https://feed.example/rss",
            now="2026-01-01T00:01:00Z")
        self.assertEqual(second["status"], "not_modified")
        self.assertEqual(calls[1][1]["If-None-Match"], '"e1"')
        self.assertEqual(calls[1][1]["If-Modified-Since"],
                         "Mon, 01 Jan 2026 00:00:00 GMT")

        third = sync_core.collect(
            self.db, "feed", fetcher=fetcher, url="https://feed.example/rss",
            now="2026-01-01T00:02:00Z")
        self.assertEqual(third["status"], "rate_limited")
        self.assertEqual(third["http_status"], 429)
        self.assertEqual(third["fail_count"], 1)
        self.assertEqual(third["retry_after"], "2026-01-01T00:03:30Z")

        fourth = sync_core.collect(
            self.db, "feed", fetcher=fetcher, url="https://feed.example/rss",
            now="2026-01-01T00:03:00Z")
        self.assertEqual(fourth["status"], "backoff")
        self.assertEqual(fourth["calls"], 0)
        self.assertEqual(fourth["remaining_seconds"], 30)
        self.assertEqual(len(calls), 3)

        fifth = sync_core.collect(
            self.db, "feed", fetcher=fetcher, url="https://feed.example/rss",
            now="2026-01-01T00:03:30Z")
        self.assertEqual(fifth["status"], "ok")
        self.assertEqual(fifth["updated"], 1)
        self.assertEqual(fifth["fail_count"], 0)
        self.assertIsNone(fifth["retry_after"])
        self.assertEqual(fifth["etag"], '"e2"')

    def test_collect_requires_fetcher_and_records_errors(self):
        sync_core.init_db(self.db)
        with self.assertRaises(ValueError):
            sync_core.collect(self.db, "feed")

        def broken(url, headers):
            raise OSError("network disabled")

        result = sync_core.collect(
            self.db, "broken", fetcher=broken, url="https://example.com/feed",
            now="2026-01-01T00:00:00Z")
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["calls"], 1)
        self.assertIn("OSError: network disabled", result["error"])
        self.assertEqual(result["fail_count"], 1)
        self.assertEqual(result["retry_after"], "2026-01-01T00:01:00Z")

        bad = sync_core.collect(
            self.db, "bad", fetcher=lambda url, headers: {"status": 500},
            url="https://example.com/feed", now="2026-01-01T00:00:00Z")
        self.assertEqual(bad["status"], "error")
        self.assertEqual(bad["fail_count"], 1)

        invalid_payload = sync_core.collect(
            self.db, "bad-payload",
            fetcher=lambda url, headers: {"status": 200, "body": "not json"},
            url="https://example.com/feed", now="2026-01-01T00:00:00Z")
        self.assertEqual(invalid_payload["status"], "error")
        self.assertIn("JSONDecodeError", invalid_payload["error"])

    def test_cli_init_status_collect_and_exit_2(self):
        init = self.run_cli("init", "--db", str(self.db), "--json")
        self.assertEqual(init.returncode, 0, init.stderr)
        init_data = json.loads(init.stdout)
        self.assertEqual(init_data["user_version"], 1)
        self.assertEqual(set(init_data["tables"]),
                         {"items", "source_cursor", "tasks", "attempts"})

        status = self.run_cli("status", "--db", str(self.db), "--json")
        self.assertEqual(status.returncode, 0, status.stderr)
        status_data = json.loads(status.stdout)
        self.assertEqual(status_data["total"], 0)
        self.assertEqual(status_data["counts"]["new"], 0)
        self.assertEqual(status_data["user_version"], 1)

        payload = self.root / "payload.json"
        payload.write_text(json.dumps([sample_item()]), encoding="utf-8")
        collect = self.run_cli(
            "collect", "--db", str(self.db), "--source", "feed",
            "--payload", str(payload), "--json")
        self.assertEqual(collect.returncode, 0, collect.stderr)
        collect_data = json.loads(collect.stdout)
        self.assertEqual(collect_data["status"], "ok")
        self.assertEqual(collect_data["inserted"], 1)
        repeat = self.run_cli(
            "collect", "--db", str(self.db), "--source", "feed",
            "--payload", str(payload), "--json")
        self.assertEqual(repeat.returncode, 0, repeat.stderr)
        self.assertEqual(json.loads(repeat.stdout)["unchanged"], 1)
        status = self.run_cli("status", "--db", str(self.db), "--json")
        self.assertEqual(json.loads(status.stdout)["total"], 1)

        dry = self.run_cli(
            "collect", "--db", str(self.db), "--source", "feed", "--dry-run",
            "--json")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(json.loads(dry.stdout)["status"], "dry_run")

        missing = self.root / "missing.db"
        missing_status = self.run_cli("status", "--db", str(missing), "--json")
        self.assertEqual(missing_status.returncode, 2)
        self.assertIn("sync_core:", missing_status.stderr)

        corrupt = self.root / "corrupt.db"
        corrupt.write_text("this is not a sqlite database", encoding="utf-8")
        corrupt_init = self.run_cli("init", "--db", str(corrupt), "--json")
        self.assertEqual(corrupt_init.returncode, 2)
        self.assertIn("sync_core:", corrupt_init.stderr)
        corrupt_status = self.run_cli("status", "--db", str(corrupt), "--json")
        self.assertEqual(corrupt_status.returncode, 2)

        dir_init = self.run_cli("init", "--db", str(self.root), "--json")
        self.assertEqual(dir_init.returncode, 2)
        dir_status = self.run_cli("status", "--db", str(self.root), "--json")
        self.assertEqual(dir_status.returncode, 2)


if __name__ == "__main__":
    unittest.main()
