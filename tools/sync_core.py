"""SQLite sync core for the hachinosu-sync pipeline (HN-16: items, cursors, backoff).

Schema follows the owner's HN specification (state/audits/session-user-messages.md,
section 5.1): PRAGMA foreign_keys=ON on every connection, WAL journal mode,
user_version=1, tables items/source_cursor/tasks/attempts, index idx_items_status
and trigger items_status_guard. Item URLs are normalized (fragment and tracking
parameters removed, meaningful query kept and sorted) and identified by
url_hash = sha256(normalized url). content_sha256 is computed over normalized
content text (CRLF -> LF, trailing whitespace stripped).

No network calls are made by this module: collect() requires an explicit fetcher
callable (the default is None). The fetcher receives (url, headers) where headers
carry conditional request values from source_cursor (If-None-Match from etag,
If-Modified-Since from last_modified) and returns a mapping:
    {"status": 200, "headers": {"ETag": "...", "Last-Modified": "..."},
     "items": [{"url", "title", "content", "published_at", "summary",
                 "score", "tags"}]}
or {"status": 200, "body": "...", "headers": {...}} together with parser(body).
Status 304 is recorded as not modified, 429 honours Retry-After, other non-2xx
codes and fetcher/parser errors are recorded as failures. A failure increments
source_cursor.fail_count and sets source_cursor.retry_after using exponential
backoff (base_delay * 2**(fail_count-1), capped at max_delay) unless a valid
Retry-After header is supplied. While retry_after is in the future collect()
returns status "backoff" without calling the fetcher.

Status machine (enforced both by the SQL trigger items_status_guard and by
set_status() raising IllegalStatusTransition):
    new -> triaged | ignored
    triaged -> draft_created | ignored
    draft_created -> applied | ignored

CLI:
  python tools\\sync_core.py init --db PATH [--json]
  python tools\\sync_core.py collect --db PATH --source NAME [--url URL]
      [--payload FILE | --fetcher MODULE:FUNCTION | --dry-run] [--json]
  python tools\\sync_core.py status --db PATH [--json]
Exit: 0 ok, 1 collector error, 2 input/db error.
"""
import argparse
import email.utils
import hashlib
import importlib
import json
import sqlite3
import sys
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "state" / "state.db"
SCHEMA_VERSION = 1
ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

STATUSES = ("new", "triaged", "draft_created", "applied", "ignored")
TRANSITIONS = {
    "new": frozenset({"triaged", "ignored"}),
    "triaged": frozenset({"draft_created", "ignored"}),
    "draft_created": frozenset({"applied", "ignored"}),
    "applied": frozenset(),
    "ignored": frozenset(),
}

TRACKING_PARAMS = frozenset({
    "fbclid", "gclid", "dclid", "gbraid", "wbraid", "msclkid", "twclid",
    "yclid", "igshid", "mc_cid", "mc_eid", "_hsenc", "_hsmi", "mkt_tok",
    "vero_id", "oly_anon_id", "oly_enc_id", "_ga", "_gl",
})
TRACKING_PREFIXES = ("utm_",)

DEFAULT_BASE_DELAY = 60
DEFAULT_MAX_DELAY = 3600

CURSOR_COLUMNS = (
    "source", "etag", "last_modified", "last_ok_at", "fail_count", "retry_after",
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS items (
  id             INTEGER PRIMARY KEY,
  url_hash       TEXT NOT NULL UNIQUE CHECK (length(url_hash) = 64),
  url            TEXT NOT NULL,
  source         TEXT NOT NULL,
  title          TEXT NOT NULL,
  content_sha256 TEXT NOT NULL,
  published_at   TEXT,
  first_seen_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  status         TEXT NOT NULL DEFAULT 'new'
                 CHECK (status IN ('new','triaged','draft_created','applied','ignored')),
  tags           TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(tags)),
  summary        TEXT,
  score          REAL,
  draft_path     TEXT
);
CREATE INDEX IF NOT EXISTS idx_items_status ON items(status, published_at);

CREATE TRIGGER IF NOT EXISTS items_status_guard
BEFORE UPDATE OF status ON items
WHEN OLD.status <> NEW.status AND NOT (
     (OLD.status='new'           AND NEW.status IN ('triaged','ignored'))
  OR (OLD.status='triaged'       AND NEW.status IN ('draft_created','ignored'))
  OR (OLD.status='draft_created' AND NEW.status IN ('applied','ignored'))
)
BEGIN SELECT RAISE(ABORT, 'illegal status transition'); END;

CREATE TABLE IF NOT EXISTS source_cursor (
  source TEXT PRIMARY KEY, etag TEXT, last_modified TEXT,
  last_ok_at TEXT, fail_count INTEGER NOT NULL DEFAULT 0, retry_after TEXT
);

CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY, contract_sha256 TEXT NOT NULL, base_commit TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN
    ('queued','running','verifying','repair','passed','accepted','blocked','rejected','error')),
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS attempts (
  task_id TEXT NOT NULL REFERENCES tasks(id),
  n INTEGER NOT NULL CHECK (n > 0),
  checkpoint_commit TEXT, diff_sha256 TEXT, failure_signature TEXT,
  model TEXT, input_tokens INTEGER, output_tokens INTEGER,
  duration_ms INTEGER, evidence_path TEXT,
  PRIMARY KEY (task_id, n)
);
"""


class IllegalStatusTransition(ValueError):
    """Raised when an item status change is not allowed by the status machine."""


def as_utc_datetime(value=None):
    """Convert None/datetime/ISO text to an aware UTC datetime without microseconds."""
    if value is None:
        dt = datetime.now(timezone.utc)
    elif isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    elif isinstance(value, str):
        dt = parse_timestamp(value)
        if dt is None:
            raise ValueError(f"invalid timestamp: {value!r}")
    else:
        raise ValueError(f"invalid timestamp type: {type(value).__name__}")
    return dt.astimezone(timezone.utc).replace(microsecond=0)


def parse_timestamp(value):
    """Parse an ISO-8601 timestamp (Z or offset) into aware UTC datetime, or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_iso(value):
    """Format a datetime/ISO string as UTC YYYY-MM-DDTHH:MM:SSZ."""
    return as_utc_datetime(value).strftime(ISO_FORMAT)


def is_tracking_param(name):
    lowered = str(name).lower()
    return lowered in TRACKING_PARAMS or lowered.startswith(TRACKING_PREFIXES)


def normalize_url(url):
    """Return the canonical URL: lower scheme/host, no fragment/tracking, sorted query."""
    if not isinstance(url, str):
        raise ValueError("url must be a string")
    text = url.strip()
    if not text or len(text) > 4096:
        raise ValueError("invalid url: empty or too long")
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValueError("invalid url: control characters")
    parts = urllib.parse.urlsplit(text)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"unsupported url scheme: {parts.scheme or '(none)'}")
    host = (parts.hostname or "").lower()
    if not host:
        raise ValueError("invalid url: missing host")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("invalid url: bad port") from exc
    if ":" in host:
        host = f"[{host}]"
    default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    netloc = host if port is None or default_port else f"{host}:{port}"
    if parts.username is not None:
        userinfo = parts.username
        if parts.password is not None:
            userinfo += ":" + parts.password
        netloc = f"{userinfo}@{netloc}"
    path = parts.path or "/"
    pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    kept = [(key, value) for key, value in pairs if not is_tracking_param(key)]
    kept.sort(key=lambda pair: (pair[0], pair[1]))
    query = urllib.parse.urlencode(kept, doseq=False)
    return urllib.parse.urlunsplit((scheme, netloc, path, query, ""))


def url_hash(url):
    """SHA-256 hex digest of the normalized URL (64 characters)."""
    return hashlib.sha256(normalize_url(url).encode("utf-8")).hexdigest()


def normalize_content(content):
    """Canonical text for hashing: LF newlines, no trailing spaces, trimmed."""
    if content is None:
        content = ""
    if isinstance(content, bytes):
        content = content.decode("utf-8", errors="replace")
    if not isinstance(content, str):
        raise ValueError("content must be text")
    text = content.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in text.split("\n")]
    return "\n".join(lines).strip()


def content_sha256(content):
    return hashlib.sha256(normalize_content(content).encode("utf-8")).hexdigest()


def connect(path, must_exist=True):
    """Open SQLite connection with foreign_keys=ON and WAL on every connection."""
    path = Path(path)
    if path.exists() and path.is_dir():
        raise IsADirectoryError(f"database path is a directory: {path}")
    if must_exist and not path.is_file():
        raise FileNotFoundError(f"database not found: {path}")
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 5000")
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def init_db(path):
    """Create the schema from the HN spec and set user_version=1 (idempotent)."""
    path = Path(path)
    if path.exists() and path.is_dir():
        raise IsADirectoryError(f"database path is a directory: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path, must_exist=False)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if isinstance(version, int) and version > SCHEMA_VERSION:
            raise ValueError(
                f"database schema version {version} is newer than {SCHEMA_VERSION}")
        conn.executescript(SCHEMA_SQL)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.commit()
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return {"db": str(path), "user_version": SCHEMA_VERSION, "tables": tables}
    finally:
        conn.close()


def _normalize_tags(tags):
    if tags is None:
        return "[]"
    if isinstance(tags, str):
        try:
            value = json.loads(tags)
        except json.JSONDecodeError as exc:
            raise ValueError("tags must be a JSON list of strings") from exc
    elif isinstance(tags, (list, tuple)):
        value = list(tags)
    else:
        raise ValueError("tags must be a list or JSON list")
    if not isinstance(value, list) or not all(isinstance(entry, str) for entry in value):
        raise ValueError("tags must be a list of strings")
    return json.dumps(value, ensure_ascii=False)


def _require_source(source):
    if not isinstance(source, str) or not source.strip():
        raise ValueError("source must be a non-empty string")
    return source.strip()


def upsert_item(conn, item, source=None):
    """Insert or update one item idempotently by normalized URL hash."""
    if not isinstance(item, dict):
        raise ValueError("item must be a mapping")
    url = item.get("url")
    if not isinstance(url, str) or not url.strip():
        raise ValueError("item url is required")
    normalized = normalize_url(url)
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    item_source = item.get("source") if item.get("source") is not None else source
    item_source = _require_source(item_source)
    title = item.get("title")
    if title is None:
        title = normalized
    if not isinstance(title, str) or not title.strip():
        raise ValueError("item title must be a non-empty string")
    title = title.strip()
    content = item.get("content", "")
    if content is not None and not isinstance(content, (str, bytes)):
        raise ValueError("item content must be text")
    content_hash = content_sha256(content)
    published_at = item.get("published_at")
    if published_at is not None:
        if not isinstance(published_at, str):
            raise ValueError("published_at must be a string or null")
        published_at = published_at.strip() or None
    summary = item.get("summary")
    if summary is not None and not isinstance(summary, str):
        raise ValueError("summary must be a string or null")
    score = item.get("score")
    if score is not None:
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            raise ValueError("score must be a number or null")
        score = float(score)
    tags_json = _normalize_tags(item.get("tags"))
    status = item.get("status", "new")
    if status not in STATUSES:
        raise ValueError(f"unknown status: {status}")
    if status != "new":
        raise IllegalStatusTransition(f"illegal status transition: new -> {status}")

    row = conn.execute(
        "SELECT id, status, content_sha256 FROM items WHERE url_hash = ?",
        (digest,)).fetchone()
    if row is None:
        cursor = conn.execute(
            "INSERT INTO items (url_hash, url, source, title, content_sha256, "
            "published_at, status, tags, summary, score) "
            "VALUES (?, ?, ?, ?, ?, ?, 'new', ?, ?, ?)",
            (digest, normalized, item_source, title, content_hash, published_at,
             tags_json, summary, score))
        return {
            "id": cursor.lastrowid, "url_hash": digest, "url": normalized,
            "content_sha256": content_hash, "status": "new", "action": "inserted",
        }

    changed = row["content_sha256"] != content_hash
    updates = [("title", title), ("content_sha256", content_hash)]
    if published_at is not None:
        updates.append(("published_at", published_at))
    if "tags" in item:
        updates.append(("tags", tags_json))
    if "score" in item:
        updates.append(("score", score))
    if changed:
        updates.append(("summary", summary))
    elif "summary" in item:
        updates.append(("summary", summary))
    assignments = ", ".join(f"{column} = ?" for column, _ in updates)
    params = [value for _, value in updates] + [row["id"]]
    conn.execute(f"UPDATE items SET {assignments} WHERE id = ?", params)
    return {
        "id": row["id"], "url_hash": digest, "url": normalized,
        "content_sha256": content_hash, "status": row["status"],
        "action": "updated" if changed else "unchanged",
    }


def collect_items(conn, items, source=None):
    """Upsert a batch of items in one transaction and return action counts."""
    if not isinstance(items, (list, tuple)):
        raise ValueError("items must be a list")
    counts = {"inserted": 0, "updated": 0, "unchanged": 0}
    with conn:
        for item in items:
            result = upsert_item(conn, item, source=source)
            counts[result["action"]] += 1
    return counts


def set_status(conn, item_id, new_status, draft_path=None, summary=None):
    """Move an item to new_status, rejecting illegal transitions in Python too."""
    if new_status not in STATUSES:
        raise ValueError(f"unknown status: {new_status}")
    row = conn.execute("SELECT id, status FROM items WHERE id = ?",
                        (item_id,)).fetchone()
    if row is None:
        raise ValueError(f"item not found: {item_id}")
    old_status = row["status"]
    if new_status != old_status and new_status not in TRANSITIONS.get(old_status, frozenset()):
        raise IllegalStatusTransition(
            f"illegal status transition: {old_status} -> {new_status}")
    fields = ["status = ?"]
    params = [new_status]
    if draft_path is not None:
        if not isinstance(draft_path, str) or not draft_path.strip():
            raise ValueError("draft_path must be a non-empty string")
        fields.append("draft_path = ?")
        params.append(draft_path)
    if summary is not None:
        if not isinstance(summary, str):
            raise ValueError("summary must be a string")
        fields.append("summary = ?")
        params.append(summary)
    params.append(item_id)
    try:
        conn.execute(
            f"UPDATE items SET {', '.join(fields)} WHERE id = ?", params)
    except sqlite3.IntegrityError as exc:
        if "illegal status transition" in str(exc):
            raise IllegalStatusTransition(
                f"illegal status transition: {old_status} -> {new_status}") from exc
        raise
    conn.commit()
    return {"id": item_id, "old_status": old_status, "status": new_status}


def get_cursor(conn, source):
    row = conn.execute(
        f"SELECT {', '.join(CURSOR_COLUMNS)} FROM source_cursor WHERE source = ?",
        (source,)).fetchone()
    return dict(row) if row is not None else None


def cursor_headers(conn, source):
    """Conditional request headers built from the stored source cursor."""
    cursor = get_cursor(conn, source)
    headers = {}
    if cursor:
        if cursor.get("etag"):
            headers["If-None-Match"] = cursor["etag"]
        if cursor.get("last_modified"):
            headers["If-Modified-Since"] = cursor["last_modified"]
    return headers


def parse_retry_after(value, now=None):
    """Parse Retry-After (delay-seconds or HTTP-date) into aware UTC datetime or None."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    base = as_utc_datetime(now)
    try:
        seconds = float(text)
    except ValueError:
        seconds = None
    if seconds is not None:
        if seconds < 0 or seconds != seconds or seconds == float("inf"):
            return None
        return (base + timedelta(seconds=seconds)).replace(microsecond=0)
    try:
        parsed = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).replace(microsecond=0)


def record_success(conn, source, etag=None, last_modified=None, now=None):
    """Record a successful/not-modified fetch; resets fail_count and retry_after."""
    source = _require_source(source)
    current = get_cursor(conn, source) or {}
    new_etag = etag if etag is not None else current.get("etag")
    new_last_modified = (last_modified if last_modified is not None
                          else current.get("last_modified"))
    timestamp = to_iso(now)
    conn.execute(
        "INSERT INTO source_cursor "
        "(source, etag, last_modified, last_ok_at, fail_count, retry_after) "
        "VALUES (?, ?, ?, ?, 0, NULL) "
        "ON CONFLICT(source) DO UPDATE SET etag = excluded.etag, "
        "last_modified = excluded.last_modified, last_ok_at = excluded.last_ok_at, "
        "fail_count = 0, retry_after = NULL",
        (source, new_etag, new_last_modified, timestamp))
    conn.commit()
    return get_cursor(conn, source)


def record_failure(conn, source, status=None, retry_after=None, now=None,
                    base_delay=DEFAULT_BASE_DELAY, max_delay=DEFAULT_MAX_DELAY):
    """Record a failure; increments fail_count and schedules retry_after."""
    source = _require_source(source)
    current = get_cursor(conn, source)
    fail_count = (current["fail_count"] if current else 0) + 1
    base = as_utc_datetime(now)
    delay_at = parse_retry_after(retry_after, now=base) if retry_after is not None else None
    if delay_at is None:
        delay_seconds = min(base_delay * (2 ** (fail_count - 1)), max_delay)
        delay_at = base + timedelta(seconds=delay_seconds)
    retry_iso = delay_at.strftime(ISO_FORMAT)
    conn.execute(
        "INSERT INTO source_cursor "
        "(source, etag, last_modified, last_ok_at, fail_count, retry_after) "
        "VALUES (?, NULL, NULL, NULL, ?, ?) "
        "ON CONFLICT(source) DO UPDATE SET fail_count = excluded.fail_count, "
        "retry_after = excluded.retry_after",
        (source, fail_count, retry_iso))
    conn.commit()
    return get_cursor(conn, source)


def backoff_state(conn, source, now=None):
    """Return whether a source is still in backoff according to retry_after."""
    cursor = get_cursor(conn, source)
    base = as_utc_datetime(now)
    fail_count = cursor["fail_count"] if cursor else 0
    retry_after = cursor["retry_after"] if cursor else None
    if not retry_after:
        return {"source": source, "blocked": False, "retry_after": None,
                "remaining_seconds": 0, "fail_count": fail_count}
    retry_at = parse_timestamp(retry_after)
    if retry_at is None:
        return {"source": source, "blocked": False, "retry_after": retry_after,
                "remaining_seconds": 0, "fail_count": fail_count}
    remaining = int((retry_at - base).total_seconds())
    return {
        "source": source, "blocked": remaining > 0, "retry_after": retry_after,
        "remaining_seconds": remaining if remaining > 0 else 0,
        "fail_count": fail_count,
    }


def _response_header(headers, name):
    if not isinstance(headers, dict):
        return None
    lowered = name.lower()
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == lowered:
            return None if value is None else str(value)
    return None


def _extract_items(response, parser=None):
    if "items" in response and response["items"] is not None:
        items = response["items"]
    elif parser is not None and "body" in response:
        items = parser(response["body"])
    elif "json" in response:
        items = response["json"]
    elif "body" in response:
        body = response["body"]
        if isinstance(body, bytes):
            body = body.decode("utf-8-sig")
        if not isinstance(body, str):
            raise ValueError("response body must be text or bytes")
        items = json.loads(body)
    else:
        raise ValueError("response has no items, body or json")
    if isinstance(items, dict) and isinstance(items.get("items"), list):
        items = items["items"]
    if not isinstance(items, list):
        raise ValueError("collector payload must be a list of items")
    return items


def collect(db_path, source, fetcher=None, url=None, parser=None, now=None,
             base_delay=DEFAULT_BASE_DELAY, max_delay=DEFAULT_MAX_DELAY):
    """Fetch one source via fetcher(url, headers) and upsert its items."""
    if fetcher is None:
        raise ValueError(
            "fetcher is required: sync_core never makes network calls on its own")
    if not callable(fetcher):
        raise ValueError("fetcher must be callable")
    source = _require_source(source)
    current_time = as_utc_datetime(now)
    conn = connect(db_path)
    try:
        state = backoff_state(conn, source, now=current_time)
        if state["blocked"]:
            return {
                "source": source, "status": "backoff", "calls": 0,
                "retry_after": state["retry_after"],
                "remaining_seconds": state["remaining_seconds"],
                "fail_count": state["fail_count"],
            }
        headers = cursor_headers(conn, source)
        try:
            response = fetcher(url, headers)
        except Exception as exc:
            cursor = record_failure(
                conn, source, now=current_time, base_delay=base_delay,
                max_delay=max_delay)
            return {
                "source": source, "status": "error", "calls": 1,
                "error": f"{type(exc).__name__}: {exc}",
                "fail_count": cursor["fail_count"],
                "retry_after": cursor["retry_after"],
            }
        if not isinstance(response, dict):
            cursor = record_failure(
                conn, source, now=current_time, base_delay=base_delay,
                max_delay=max_delay)
            return {
                "source": source, "status": "error", "calls": 1,
                "error": "fetcher must return a mapping",
                "fail_count": cursor["fail_count"],
                "retry_after": cursor["retry_after"],
            }
        http_status = response.get("status", 200)
        if isinstance(http_status, bool) or not isinstance(http_status, int):
            cursor = record_failure(
                conn, source, now=current_time, base_delay=base_delay,
                max_delay=max_delay)
            return {
                "source": source, "status": "error", "calls": 1,
                "error": f"invalid response status: {http_status!r}",
                "fail_count": cursor["fail_count"],
                "retry_after": cursor["retry_after"],
            }
        response_headers = response.get("headers") if isinstance(
            response.get("headers"), dict) else {}
        if http_status == 304:
            cursor = record_success(conn, source, now=current_time)
            return {
                "source": source, "status": "not_modified", "calls": 1,
                "http_status": 304, "fail_count": 0,
                "retry_after": None, "etag": cursor["etag"],
                "last_modified": cursor["last_modified"],
            }
        if http_status == 429 or http_status >= 400:
            header_retry_after = _response_header(response_headers, "Retry-After")
            cursor = record_failure(
                conn, source, status=http_status, retry_after=header_retry_after,
                now=current_time, base_delay=base_delay, max_delay=max_delay)
            return {
                "source": source,
                "status": "rate_limited" if http_status == 429 else "error",
                "calls": 1, "http_status": http_status,
                "fail_count": cursor["fail_count"],
                "retry_after": cursor["retry_after"],
            }
        if not 200 <= http_status < 300:
            cursor = record_failure(
                conn, source, status=http_status,
                retry_after=_response_header(response_headers, "Retry-After"),
                now=current_time, base_delay=base_delay, max_delay=max_delay)
            return {
                "source": source, "status": "error", "calls": 1,
                "http_status": http_status, "fail_count": cursor["fail_count"],
                "retry_after": cursor["retry_after"],
            }
        try:
            items = _extract_items(response, parser=parser)
            counts = collect_items(conn, items, source=source)
        except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            cursor = record_failure(
                conn, source, status=http_status, now=current_time,
                base_delay=base_delay, max_delay=max_delay)
            return {
                "source": source, "status": "error", "calls": 1,
                "http_status": http_status,
                "error": f"{type(exc).__name__}: {exc}",
                "fail_count": cursor["fail_count"],
                "retry_after": cursor["retry_after"],
            }
        cursor = record_success(
            conn, source,
            etag=_response_header(response_headers, "ETag"),
            last_modified=_response_header(response_headers, "Last-Modified"),
            now=current_time)
        return {
            "source": source, "status": "ok", "calls": 1,
            "http_status": http_status,
            "inserted": counts["inserted"], "updated": counts["updated"],
            "unchanged": counts["unchanged"],
            "fail_count": 0, "retry_after": None,
            "etag": cursor["etag"], "last_modified": cursor["last_modified"],
            "last_ok_at": cursor["last_ok_at"],
        }
    finally:
        conn.close()


def status(db_path):
    """Read-only database summary for CLI status."""
    conn = connect(db_path)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        counts = {name: 0 for name in STATUSES}
        for row in conn.execute("SELECT status, COUNT(*) AS n FROM items GROUP BY status"):
            if row["status"] in counts:
                counts[row["status"]] = row["n"]
        total = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        cursors = [dict(row) for row in conn.execute(
            f"SELECT {', '.join(CURSOR_COLUMNS)} FROM source_cursor ORDER BY source")]
        tasks = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        attempts = conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
        return {
            "db": str(db_path), "user_version": version,
            "journal_mode": journal_mode, "total": total, "counts": counts,
            "cursors": cursors, "tasks": tasks, "attempts": attempts,
        }
    finally:
        conn.close()


def _build_fetcher(args):
    if args.payload:
        payload_path = Path(args.payload)
        payload = json.loads(payload_path.read_text(encoding="utf-8-sig"))
        if isinstance(payload, dict) and isinstance(payload.get("items"), list):
            items = payload["items"]
        elif isinstance(payload, list):
            items = payload
        else:
            raise ValueError(
                "payload must be a list of items or an object with an items list")

        def payload_fetcher(_url, _headers, _items=items):
            return {"status": 200, "headers": {}, "items": _items}

        return payload_fetcher
    if args.fetcher:
        if ":" not in args.fetcher:
            raise ValueError("--fetcher must be MODULE:FUNCTION")
        if not args.url:
            raise ValueError("--url is required with --fetcher")
        module_name, function_name = args.fetcher.split(":", 1)
        for candidate in (str(Path.cwd()), str(ROOT), str(ROOT / "tools")):
            if candidate not in sys.path:
                sys.path.insert(0, candidate)
        module = importlib.import_module(module_name)  # affected-ignore: CLI-provided fetcher module
        function = getattr(module, function_name)
        if not callable(function):
            raise ValueError(f"fetcher is not callable: {args.fetcher}")
        return function
    raise ValueError(
        "collect requires --payload, --fetcher MODULE:FUNCTION or --dry-run")


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8")
            except (OSError, ValueError) as exc:
                print(f"sync_core: stream reconfigure failed: {type(exc).__name__}: {exc}",
                      file=sys.stderr)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    init_command = sub.add_parser("init", help="create the state.db schema")
    init_command.add_argument("--db", default=str(DEFAULT_DB))
    init_command.add_argument("--json", action="store_true")
    collect_command = sub.add_parser("collect", help="collect one source")
    collect_command.add_argument("--db", default=str(DEFAULT_DB))
    collect_command.add_argument("--source", required=True)
    collect_command.add_argument("--url", default=None)
    collect_command.add_argument("--payload", default=None)
    collect_command.add_argument("--fetcher", default=None)
    collect_command.add_argument("--dry-run", action="store_true")
    collect_command.add_argument("--json", action="store_true")
    status_command = sub.add_parser("status", help="show item counts and cursors")
    status_command.add_argument("--db", default=str(DEFAULT_DB))
    status_command.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            result = init_db(args.db)
            code = 0
        elif args.command == "status":
            result = status(args.db)
            code = 0
        elif args.dry_run:
            conn = connect(args.db)
            try:
                result = {
                    "source": args.source, "status": "dry_run", "calls": 0,
                    "backoff": backoff_state(conn, args.source),
                    "headers": cursor_headers(conn, args.source),
                    "cursor": get_cursor(conn, args.source),
                }
            finally:
                conn.close()
            code = 0
        else:
            fetcher = _build_fetcher(args)
            result = collect(args.db, args.source, fetcher=fetcher, url=args.url)
            code = 0 if result["status"] in ("ok", "not_modified", "backoff") else 1
    except (OSError, ValueError, sqlite3.Error, ImportError, AttributeError) as exc:
        print(f"sync_core: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    elif args.command == "init":
        print(f"sync_core: initialized {result['db']} "
              f"(user_version={result['user_version']}, "
              f"tables={', '.join(result['tables'])})")
    elif args.command == "status":
        counts = ", ".join(f"{name}={value}" for name, value in result["counts"].items())
        print(f"sync_core: db={result['db']} user_version={result['user_version']} "
              f"journal_mode={result['journal_mode']} total={result['total']} "
              f"{counts} cursors={len(result['cursors'])}")
    else:
        print(f"sync_core: collect source={result.get('source')} "
              f"status={result.get('status')} calls={result.get('calls', 0)} "
              f"inserted={result.get('inserted', 0)} "
              f"updated={result.get('updated', 0)} "
              f"unchanged={result.get('unchanged', 0)}")
        if result.get("retry_after"):
            print(f"  retry_after={result['retry_after']}")
        if result.get("error"):
            print(f"  error={result['error']}")
    return code


if __name__ == "__main__":
    sys.exit(main())
