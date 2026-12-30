"""compaction.py - эталонные примитивы компакции контекста (wiki\\long-running.md).

Контракт: фиксированные секции чекпойнта, порог с резервом, cut points только
на границах сообщений и никогда внутри пары tool call/result.

Использование как библиотеки:
    from compaction import threshold, choose_cut, render_checkpoint

CLI:
    python tools\\compaction.py checkpoint <session.json> <out> --root . \\
        [--soft-threshold N] [--hard-threshold N] [--usage-anchor VALUE] \\
        [--usage-max-age SEC] [--first-kept N] [--resume PREV_DIR] [--budgets handoff.json]
    python tools\\compaction.py hook --root . --input - --output <dir> [...]
    python tools\\compaction.py edit-context [--json]  (JSON stdin -> JSON stdout)

Два порога: мягкий заменяет старые tool-результаты плейсхолдером
(`edit_tool_results`), жёсткий запускает компакцию (`would_compact`).
Usage anchor и `first_kept` сохраняются в checkpoint.json и переживают `--resume`.
"""
import argparse
import hashlib
import json
import re
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path

SECTIONS = [
    "Goal",
    "Pending asks",
    "In progress",
    "Next",
    "Done",
    "Decisions",
    "Constraints",
    "Exact identifiers",
    "Unverified",
]


def threshold(window, reserve):
    return min(int(window * 0.85), window - reserve)


def estimate_tokens(text):
    return max(1, len(text) // 4)


def estimate_messages_tokens(messages):
    if not isinstance(messages, list):
        raise ValueError("expected messages")
    return sum(estimate_tokens(str(message)) for message in messages)


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _nonneg_int(value):
    if type(value) is int and value >= 0:
        return value
    return None


def usage_tokens(usage):
    """Token count from provider usage (input + output) or None."""
    if not isinstance(usage, dict):
        return None
    nested = usage.get("tokens")
    if isinstance(nested, dict):
        return usage_tokens(nested)
    for key in ("tokens", "total_tokens"):
        if key in usage:
            return _nonneg_int(usage[key])
    input_value = None
    for key in ("input_tokens", "prompt_tokens", "input"):
        if key in usage:
            input_value = _nonneg_int(usage[key])
            if input_value is None:
                return None
            break
    output_value = 0
    for key in ("output_tokens", "completion_tokens", "output"):
        if key in usage:
            parsed = _nonneg_int(usage[key])
            if parsed is None:
                return None
            output_value = parsed
            break
    if input_value is None:
        return None
    return input_value + output_value


def _parse_timestamp(value):
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _messages_digest(messages):
    payload = json.dumps(messages, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def normalize_usage_anchor(value, messages_count=None):
    """Normalize a provider usage anchor: tokens, message boundary and prefix hash."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("invalid usage anchor")
    if type(value) is int:
        if value <= 0:
            raise ValueError("invalid usage anchor")
        anchor = {"tokens": value}
    elif isinstance(value, dict):
        tokens = usage_tokens(value)
        if tokens is None or tokens <= 0:
            raise ValueError("invalid usage anchor")
        anchor = {"tokens": tokens}
        count = value.get("messages", value.get("message_count"))
        if count is not None:
            if type(count) is not int or count < 0:
                raise ValueError("invalid usage anchor")
            anchor["messages"] = count
        captured = value.get("captured_at")
        if captured is not None:
            if _parse_timestamp(captured) is None:
                raise ValueError("invalid usage anchor")
            anchor["captured_at"] = captured
        prefix = value.get("prefix_sha256")
        if prefix is not None:
            if not isinstance(prefix, str) or not re.fullmatch(r"[0-9a-f]{64}", prefix):
                raise ValueError("invalid usage anchor")
            anchor["prefix_sha256"] = prefix
    else:
        raise ValueError("invalid usage anchor")
    if "messages" not in anchor and messages_count is not None:
        if type(messages_count) is not int or messages_count < 0:
            raise ValueError("invalid messages count")
        anchor["messages"] = messages_count
    if "captured_at" not in anchor:
        anchor["captured_at"] = now_iso()
    return anchor


def resolve_context_tokens(messages, usage_anchor=None, max_age_s=None, now=None):
    """Resolve context size from a fresh usage anchor plus estimate of new messages.
    Falls back to estimate_tokens with an explicit source when absent or stale."""
    if not isinstance(messages, list) or not all(isinstance(message, dict) for message in messages):
        raise ValueError("expected messages")
    if max_age_s is not None and (type(max_age_s) is not int or max_age_s < 0):
        raise ValueError("invalid usage max age")
    estimate = estimate_messages_tokens(messages)
    result = {
        "tokens": estimate,
        "source": "estimate",
        "tokens_estimate": estimate,
        "anchor": None,
        "stale_reason": None,
    }
    if usage_anchor is None:
        result["stale_reason"] = "missing"
        return result
    anchor = normalize_usage_anchor(usage_anchor, len(messages))
    count = anchor["messages"]
    stale_reason = None
    if count > len(messages):
        stale_reason = "message_count"
    elif "prefix_sha256" in anchor and anchor["prefix_sha256"] != _messages_digest(messages[:count]):
        stale_reason = "prefix"
    elif max_age_s is not None:
        captured = _parse_timestamp(anchor.get("captured_at"))
        if now is None:
            current = datetime.now(timezone.utc)
        elif isinstance(now, str):
            current = _parse_timestamp(now)
            if current is None:
                raise ValueError("invalid now timestamp")
        elif isinstance(now, datetime):
            current = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        else:
            raise ValueError("invalid now timestamp")
        if captured is None:
            stale_reason = "captured_at"
        elif (current - captured).total_seconds() > max_age_s:
            stale_reason = "expired"
    if stale_reason is not None:
        result["stale_reason"] = stale_reason
        return result
    anchor["prefix_sha256"] = _messages_digest(messages[:count])
    result.update({
        "tokens": anchor["tokens"] + estimate_messages_tokens(messages[count:]),
        "source": "usage",
        "anchor": anchor,
    })
    return result


def _optional_threshold(value, name):
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ValueError(f"invalid {name}")
    return value


def _last_boundary(messages, limit):
    """Keep the entire open group, including any results already received."""
    boundary = 0
    pending = set()
    for index in range(limit):
        message = messages[index]
        calls = message.get("tool_calls")
        if calls is not None:
            if not isinstance(calls, (list, tuple)):
                raise ValueError("invalid tool calls")
            for call in calls:
                key = call.get("id") if isinstance(call, dict) else call
                if not isinstance(key, str):
                    raise ValueError("expected string tool call id")
                if not key.strip() or key in pending:
                    raise ValueError("missing/duplicate tool call id")
                pending.add(key)
        if message.get("tool_call_id") is not None:
            key = message["tool_call_id"]
            if not isinstance(key, str):
                raise ValueError("expected string tool result id")
            if key not in pending:
                raise ValueError("unexpected tool result")
            pending.remove(key)
        if not pending:
            boundary = index + 1
    return boundary


def is_pair_boundary(messages, i):
    """Разрез допустим, когда каждый вызов перед ним получил результат."""
    return 0 <= i <= len(messages) and _last_boundary(messages, i) == i


def _first_kept_index(messages, first_kept):
    if first_kept is None:
        return None
    if type(first_kept) is not int or first_kept < 0:
        raise ValueError("invalid first_kept")
    if first_kept > len(messages):
        raise ValueError("invalid first_kept")
    if _last_boundary(messages, first_kept) != first_kept:
        raise ValueError("first_kept is not a pair boundary")
    return first_kept


def choose_cut(messages, budget, first_kept=None):
    """Индекс начала сохраняемого хвоста: копим с конца до бюджета, затем отступаем до границы.
    `first_kept` (firstKeptEntryId) не даёт вернуть сообщения, уже отрезанные прошлой компакцией."""
    first = _first_kept_index(messages, first_kept)
    total, cut = 0, len(messages)
    for index in range(len(messages) - 1, -1, -1):
        total += estimate_tokens(str(messages[index]))
        if total > budget:
            break
        cut = index
    cut = _last_boundary(messages, cut)
    if first is not None and cut < first:
        cut = first
    return cut


def edit_tool_results(messages, trigger, keep, placeholder="[tool output omitted]", tokens=None):
    """Replace old tool results with a placeholder once the transcript exceeds trigger tokens.
    Keeps the last `keep` tool results and never removes messages, so tool call/result
    pairs stay intact. `tokens` is an optional measured/anchored token count instead of
    the local estimate."""
    if type(trigger) is not int or trigger < 0:
        raise ValueError("invalid trigger")
    if type(keep) is not int or keep < 0:
        raise ValueError("invalid keep")
    if not isinstance(placeholder, str) or not placeholder:
        raise ValueError("invalid placeholder")
    if tokens is not None and (type(tokens) is not int or tokens < 0):
        raise ValueError("invalid tokens")
    result = [dict(message) for message in messages]
    current = estimate_messages_tokens(result) if tokens is None else tokens
    if current <= trigger:
        return result
    tool_indexes = [index for index, message in enumerate(result)
                     if message.get("role") == "tool"]
    to_edit = tool_indexes[:-keep] if keep else tool_indexes
    for index in to_edit:
        content = result[index].get("content")
        if content:
            result[index]["content_chars"] = len(str(content))
            result[index]["content"] = placeholder
    return result


# handoff_due сообщает клиенту о необходимости сохранить передачу.
# Решение об открытии новой сессии остаётся у клиента.
def handoff_status(tokens, hard_threshold):
    """Signal a fresh session early, even when the host omits window metadata."""
    ceiling = min(500_000, hard_threshold) if hard_threshold is not None else 500_000
    warn = min(400_000, hard_threshold * 3 // 4) if hard_threshold is not None else 400_000
    return {
        "handoff_at": warn,
        "handoff_due": tokens >= warn,
        "session_limit": ceiling,
    }


def budget_thresholds(budgets):
    """Derive soft/hard thresholds from HN-12 context budgets."""
    if isinstance(budgets, dict) and isinstance(budgets.get("budgets"), dict):
        budgets = budgets["budgets"]
    if not isinstance(budgets, dict):
        raise ValueError("invalid budgets")
    working = budgets.get("working_budget")
    hard_cap = budgets.get("hard_cap")
    reserve = budgets.get("output_reserve")
    compact_at = budgets.get("compact_at")
    for value in (working, hard_cap, reserve):
        if type(value) is not int:
            raise ValueError("invalid budgets")
    if isinstance(compact_at, bool) or not isinstance(compact_at, (int, float)):
        raise ValueError("invalid budgets")
    if not (0 < working <= hard_cap):
        raise ValueError("invalid budgets")
    if not (0 <= reserve < working):
        raise ValueError("invalid budgets")
    if not (0 < compact_at < 1):
        raise ValueError("invalid budgets")
    return {
        "soft_threshold": int(working * compact_at),
        "hard_threshold": hard_cap - reserve,
    }


def parse_usage_anchor(value):
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("invalid usage anchor")
    if isinstance(value, (int, dict)):
        return normalize_usage_anchor(value)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("invalid usage anchor")
    text = value.strip()
    if text.isdigit():
        return normalize_usage_anchor(int(text))
    if text.startswith("{"):
        data = json.loads(text)
    else:
        candidate = Path(text)
        if candidate.is_file():
            data = json.loads(read_input_file(candidate).decode("utf-8-sig"))
        else:
            data = json.loads(text)
    return normalize_usage_anchor(data)


def load_budget_thresholds(path):
    data = json.loads(read_input_file(path).decode("utf-8-sig"))
    return budget_thresholds(data)


def edit_context(payload, soft_threshold=None, hard_threshold=None, keep=None,
                  placeholder=None, usage_anchor=None, max_age_s=None,
                  first_kept=None, budgets=None):
    """Pure before-model context editing hook: soft edits old tool results,
    hard threshold signals that full compaction is needed. Returns JSON-ready dict."""
    if isinstance(payload, dict):
        raw_messages = payload.get("messages")
        config = payload
    elif isinstance(payload, list):
        raw_messages = payload
        config = {}
    else:
        raise ValueError("expected messages")
    if raw_messages is None:
        raise ValueError("expected messages")
    if soft_threshold is None:
        soft_threshold = config.get("soft_threshold", config.get("edit_trigger"))
    if hard_threshold is None:
        hard_threshold = config.get("hard_threshold")
    if keep is None:
        keep = config.get("keep", config.get("edit_keep", 0))
    if placeholder is None:
        placeholder = config.get("placeholder", "[tool output omitted]")
    if first_kept is None:
        first_kept = config.get("first_kept")
    if usage_anchor is None:
        usage_anchor = config.get("usage_anchor", config.get("usage"))
    if max_age_s is None:
        max_age_s = config.get("usage_max_age", config.get("max_age_s"))
    if budgets is None and config.get("budgets") is not None:
        budgets = config["budgets"]
    if budgets is not None:
        derived = budget_thresholds(budgets)
        if soft_threshold is None:
            soft_threshold = derived["soft_threshold"]
        if hard_threshold is None:
            hard_threshold = derived["hard_threshold"]
    soft_threshold = _optional_threshold(soft_threshold, "soft threshold")
    hard_threshold = _optional_threshold(hard_threshold, "hard threshold")
    if type(keep) is not int or keep < 0:
        raise ValueError("invalid keep")
    if not isinstance(placeholder, str) or not placeholder:
        raise ValueError("invalid placeholder")
    messages = normalize_messages(raw_messages, include_text=True)
    if first_kept is not None:
        _first_kept_index(messages, first_kept)
    usage = resolve_context_tokens(messages, usage_anchor, max_age_s=max_age_s)
    tool_results_edited = 0
    if soft_threshold is not None:
        edited = edit_tool_results(messages, soft_threshold, keep, placeholder,
                                    tokens=usage["tokens"])
        tool_results_edited = sum(1 for before, after in zip(messages, edited)
                                    if before != after)
        messages = edited
    would_compact = usage["tokens"] >= 500_000 or (
        hard_threshold is not None and usage["tokens"] > hard_threshold
    )
    if would_compact:
        action = "compact"
    elif tool_results_edited:
        action = "edit"
    else:
        action = "none"
    return {
        "messages": messages,
        "tokens": usage["tokens"],
        "token_source": usage["source"],
        "tokens_estimate": usage["tokens_estimate"],
        "usage_anchor": usage["anchor"],
        "usage_stale_reason": usage["stale_reason"],
        "soft_threshold": soft_threshold,
        "hard_threshold": hard_threshold,
        "first_kept": first_kept,
        "tool_results_edited": tool_results_edited,
        **handoff_status(usage["tokens"], hard_threshold),
        "would_compact": would_compact,
        "action": action,
    }


def render_checkpoint(sections):
    lines = []
    for name in SECTIONS:
        value = (sections or {}).get(name)
        lines.append(f"## {name}")
        if isinstance(value, list):
            lines.extend(f"- {item}" for item in value) if value else lines.append("- (пусто)")
        else:
            lines.append(str(value) if value else "- (пусто)")
    return "\n".join(lines)


PROTECTED_DEFAULT = ("AGENTS.md", "CLAUDE.md")
MAX_PROTECTED_BYTES = 2_000_000
MAX_INPUT_BYTES = 64_000_000
READ_CHUNK_BYTES = 1_048_576


def _resolve_protected(root, protected):
    selected = list(PROTECTED_DEFAULT if protected is None else protected)
    if protected is None or tuple(selected) == tuple(PROTECTED_DEFAULT):
        root_path = Path(root)
        return [name for name in selected if (root_path / name).is_file()]
    return selected


def _relative(name):
    if (not isinstance(name, str) or not name or name.startswith(("/", "\\"))
            or ":" in name):
        raise ValueError("invalid protected path")
    path = Path(name)
    if path.is_absolute() or path.anchor or path.root or path.drive or ".." in path.parts:
        raise ValueError("protected path outside root")
    return path


def _read_limited(stream, limit):
    chunks = []
    total = 0
    while True:
        chunk = stream.read(min(READ_CHUNK_BYTES, limit + 1 - total))
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise ValueError("input too large")
        chunks.append(chunk)
    return b"".join(chunks)


def read_input_file(input_path):
    path = Path(input_path)
    if path.stat().st_size > MAX_INPUT_BYTES:
        raise ValueError("input too large")
    with path.open("rb") as handle:
        return _read_limited(handle, MAX_INPUT_BYTES)


def snapshot_protected(root, paths):
    root = Path(root).resolve()
    rows = []
    for name in paths:
        relative = _relative(name)
        path = root / relative
        try:
            resolved = path.resolve(strict=True)
        except OSError as exc:
            raise ValueError("missing protected file") from exc
        if resolved != path or root not in resolved.parents:
            raise ValueError("indirect protected file")
        try:
            info = path.stat()
        except OSError as exc:
            raise ValueError("missing protected file") from exc
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("indirect protected file")
        if info.st_size > MAX_PROTECTED_BYTES:
            raise ValueError("protected file too large")
        with path.open("rb") as handle:
            raw = handle.read(MAX_PROTECTED_BYTES + 1)
        if len(raw) > MAX_PROTECTED_BYTES:
            raise ValueError("protected file too large")
        rows.append({"path": relative.as_posix(), "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)})
    return rows


def verify_protected(root, snapshots):
    expected = [{"path": row["path"], "sha256": row["sha256"], "bytes": row["bytes"]} for row in snapshots]
    actual = snapshot_protected(root, [row["path"] for row in expected])
    if actual != expected:
        raise ValueError("protected files changed")
    return True


def _safe_call(call):
    if isinstance(call, dict):
        return {key: call[key] for key in ("id", "name") if key in call}
    return call


def _redact(message, include_text):
    if include_text:
        return dict(message)
    result = {}
    if "role" in message:
        result["role"] = message["role"]
    for key in ("content", "text"):
        if key in message:
            result[f"{key}_chars"] = len(str(message.get(key) or ""))
            result[key] = ""
    if "tool_calls" in message:
        calls = message["tool_calls"]
        result["tool_calls"] = [_safe_call(call) for call in calls] if isinstance(calls, list) else calls
    if "tool_call_id" in message:
        result["tool_call_id"] = message["tool_call_id"]
    return result


def _tool_output(state):
    if not isinstance(state, dict):
        return ""
    for key in ("output", "content", "error"):
        if key not in state:
            continue
        value = state[key]
        if value is None:
            continue
        if key == "content" and isinstance(value, list):
            texts = [item["text"] for item in value
                     if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)]
            return "\n".join(texts) if texts else json.dumps(value, ensure_ascii=False)
        if isinstance(value, str):
            return value
        return json.dumps(value, ensure_ascii=False)
    return ""


FLAT_ROLES = {"user": "user", "system": "system", "synthetic": "user", "compaction": "system"}


def _opencode_flat_messages(messages, include_text):
    result = []
    for item in messages:
        if not isinstance(item, dict):
            raise ValueError("invalid message")
        kind = item.get("type")
        if kind in FLAT_ROLES:
            text = item.get("summary", item.get("text", "")) if kind == "compaction" else item.get("text", "")
            if text is None:
                text = ""
            if not isinstance(text, str):
                raise ValueError("invalid message text")
            result.append(_redact({"role": FLAT_ROLES[kind], "content": text}, include_text))
        elif kind == "assistant":
            parts = item.get("content")
            if isinstance(parts, str):
                parts = [{"type": "text", "text": parts}]
            if not isinstance(parts, list):
                raise ValueError("invalid parts")
            for part in parts:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text":
                    text = part.get("text") or ""
                    if not isinstance(text, str):
                        raise ValueError("invalid text part")
                    result.append(_redact({"role": "assistant", "content": text}, include_text))
                elif part.get("type") == "tool":
                    call_id = part.get("id") or part.get("callID")
                    if not isinstance(call_id, str) or not call_id.strip():
                        raise ValueError("missing tool call id")
                    name = part.get("name") or part.get("tool") or "unknown"
                    result.append({"role": "assistant", "tool_calls": [{"id": call_id, "name": str(name)}]})
                    result.append(_redact({"role": "tool", "tool_call_id": call_id,
                                           "content": _tool_output(part.get("state"))}, include_text))
        elif kind in ("idle", "model-switched"):
            continue
        else:
            raise ValueError("unknown OpenCode message type")
    return result


def opencode_messages(export, include_text=False):
    if not isinstance(export, dict) or not isinstance(export.get("messages"), list):
        raise ValueError("expected OpenCode export")
    messages = export["messages"]
    if any(isinstance(item, dict) and "type" in item and "role" not in item for item in messages):
        return _opencode_flat_messages(messages, include_text)
    result = []
    for item in messages:
        if not isinstance(item, dict):
            raise ValueError("invalid message")
        info = item.get("info") if isinstance(item.get("info"), dict) else {}
        parts = item.get("parts")
        if not isinstance(parts, list):
            raise ValueError("invalid parts")
        role = info.get("role", "unknown")
        for part in parts:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                result.append(_redact({"role": role, "content": part.get("text") or ""}, include_text))
            elif part.get("type") == "tool":
                call_id = part.get("callID") or part.get("id")
                if not isinstance(call_id, str) or not call_id.strip():
                    raise ValueError("missing tool call id")
                result.append({"role": "assistant", "tool_calls": [{"id": call_id, "name": part.get("tool", "unknown")}]})
                state = part.get("state") if isinstance(part.get("state"), dict) else {}
                result.append(_redact({"role": "tool", "tool_call_id": call_id,
                                       "content": _tool_output(state)}, include_text))
    return result


def _is_opencode_messages(messages):
    return any(isinstance(item, dict) and ("parts" in item or ("type" in item and "role" not in item))
               for item in messages)


def normalize_messages(data, include_text=False):
    if isinstance(data, list):
        if _is_opencode_messages(data):
            return opencode_messages({"messages": data}, include_text)
        messages = data
    elif isinstance(data, dict) and isinstance(data.get("messages"), list):
        raw = data["messages"]
        if _is_opencode_messages(raw):
            return opencode_messages(data, include_text)
        if all(isinstance(item, dict) and any(key in item for key in ("role", "content", "tool_calls", "tool_call_id"))
               for item in raw):
            messages = raw
        else:
            return opencode_messages(data, include_text)
    else:
        raise ValueError("expected messages")
    if not all(isinstance(message, dict) for message in messages):
        raise ValueError("invalid message")
    return [_redact(message, include_text) for message in messages]


def _sections(value):
    if value is None:
        value = {}
    if not isinstance(value, dict) or set(value) - set(SECTIONS):
        raise ValueError("invalid checkpoint sections")
    return {name: value.get(name, "") for name in SECTIONS}


def build_checkpoint(messages, sections, root, protected=None, budget=2000,
                      first_kept=None, compact=True):
    if not isinstance(messages, list) or not all(isinstance(message, dict) for message in messages):
        raise ValueError("expected normalized messages")
    if not isinstance(budget, int) or isinstance(budget, bool) or budget < 0:
        raise ValueError("invalid budget")
    if not isinstance(compact, bool):
        raise ValueError("invalid compact flag")
    snapshots = snapshot_protected(root, _resolve_protected(root, protected))
    if compact:
        cut = choose_cut(messages, budget, first_kept=first_kept)
    else:
        first = _first_kept_index(messages, first_kept)
        cut = 0 if first is None else first
    checkpoint = {
        "schema": 1,
        "sections": _sections(sections),
        "protected": snapshots,
        "cut": cut,
        "first_kept": cut,
        "tail": messages[cut:],
    }
    verify_protected(root, snapshots)
    return checkpoint


def load_checkpoint_metadata(directory):
    path = Path(directory)
    if path.is_dir():
        path = path / "checkpoint.json"
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("invalid checkpoint metadata")
    if data.get("schema") != 1:
        raise ValueError("unsupported checkpoint schema")
    return data


def resume_state(directory):
    metadata = load_checkpoint_metadata(directory)
    first_kept = metadata.get("first_kept", metadata.get("cut"))
    if type(first_kept) is not int or first_kept < 0:
        raise ValueError("invalid checkpoint first_kept")
    return {"first_kept": first_kept, "usage_anchor": metadata.get("usage_anchor")}


PATH_TOKEN = re.compile(
    r"(?:[A-Za-z]:)?(?:[\\/]?[A-Za-z0-9_.-]+)+[\\/][A-Za-z0-9_.-]+"
    r"|(?<![\w./-])[A-Za-z0-9_-][A-Za-z0-9_.-]*\.[A-Za-z0-9]{1,8}")


def extract_identifiers(messages, root, limit=100):
    """Existing files under root mentioned in user/assistant/system text."""
    root = Path(root).resolve()
    found = set()
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in ("user", "assistant", "system"):
            continue
        content = message.get("content")
        if not isinstance(content, str):
            continue
        for match in PATH_TOKEN.finditer(content):
            raw = match.group(0).strip(".,;:!?()[]{}'\"`")
            if not raw:
                continue
            candidate = Path(raw)
            if not candidate.is_absolute():
                candidate = root / raw.replace("\\", "/")
            try:
                resolved = candidate.resolve(strict=True)
            except OSError:
                continue
            if resolved.is_file() and root in resolved.parents:
                found.add(resolved.relative_to(root).as_posix())
                if len(found) >= limit:
                    return sorted(found)
    return sorted(found)


def write_checkpoint_bytes(raw, output_dir, root, protected=None, budget=2000,
                            sections=None, include_text=False, edit_trigger=None, edit_keep=0,
                            soft_threshold=None, hard_threshold=None, usage_anchor=None,
                            usage_max_age=None, first_kept=None, resume=None):
    if not isinstance(raw, (bytes, bytearray)):
        raise ValueError("expected bytes")
    raw = bytes(raw)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("input too large")
    soft_threshold = _optional_threshold(soft_threshold, "soft threshold")
    hard_threshold = _optional_threshold(hard_threshold, "hard threshold")
    if first_kept is not None and (type(first_kept) is not int or first_kept < 0):
        raise ValueError("invalid first_kept")
    resumed_from = None
    if resume is not None:
        previous = resume_state(resume)
        resumed_from = Path(resume).as_posix()
        if first_kept is None:
            first_kept = previous["first_kept"]
        else:
            first_kept = max(first_kept, previous["first_kept"])
        if usage_anchor is None:
            usage_anchor = previous["usage_anchor"]
    data = json.loads(raw.decode("utf-8-sig"))
    full_messages = normalize_messages(data, include_text=True)
    usage = resolve_context_tokens(full_messages, usage_anchor, max_age_s=usage_max_age)
    tool_results_edited = 0
    if soft_threshold is not None:
        edited = edit_tool_results(full_messages, soft_threshold, edit_keep,
                                    tokens=usage["tokens"])
        tool_results_edited = sum(1 for before, after in zip(full_messages, edited)
                                    if before != after)
        full_messages = edited
    elif edit_trigger is not None:
        edited = edit_tool_results(full_messages, edit_trigger, edit_keep)
        tool_results_edited = sum(1 for before, after in zip(full_messages, edited)
                                    if before != after)
        full_messages = edited
    messages = full_messages if include_text else [_redact(item, False) for item in full_messages]
    base_sections = _sections(sections)
    identifiers = extract_identifiers(full_messages, root)
    if not base_sections.get("Exact identifiers") and identifiers:
        base_sections["Exact identifiers"] = identifiers
    would_compact = hard_threshold is None or usage["tokens"] >= 500_000 or usage["tokens"] > hard_threshold
    checkpoint = build_checkpoint(messages, base_sections, root, protected, budget,
                                   first_kept=first_kept, compact=would_compact)
    output = Path(output_dir)
    if output.exists():
        raise ValueError("output already exists")
    output.mkdir(parents=True)
    metadata = {key: value for key, value in checkpoint.items() if key != "tail"}
    metadata.update({
        "created": now_iso(),
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "tail_file": "tail.jsonl",
        "include_text": include_text,
        "normalized_messages": len(messages),
        "tail_messages": len(checkpoint["tail"]),
        "extracted_identifiers": len(identifiers),
        "tokens": usage["tokens"],
        "token_source": usage["source"],
        "tokens_estimate": usage["tokens_estimate"],
        "usage_anchor": usage["anchor"],
        "usage_stale_reason": usage["stale_reason"],
        "soft_threshold": soft_threshold if soft_threshold is not None else edit_trigger,
        "hard_threshold": hard_threshold,
        **handoff_status(usage["tokens"], hard_threshold),
        "would_compact": would_compact,
        "tool_results_edited": tool_results_edited,
    })
    if resumed_from is not None:
        metadata["resumed_from"] = resumed_from
    (output / "checkpoint.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=1), encoding="utf-8")
    (output / "tail.jsonl").write_text("".join(json.dumps(message, ensure_ascii=False) + "\n"
                                                for message in checkpoint["tail"]), encoding="utf-8")
    protected_lines = "\n".join(f"- {row['path']} · {row['sha256']}" for row in checkpoint["protected"])
    markdown = render_checkpoint(checkpoint["sections"]) + "\n\n## Protected files\n" + protected_lines
    markdown += f"\n\n- Source SHA-256: {metadata['source_sha256']}\n"
    (output / "checkpoint.md").write_text(markdown, encoding="utf-8")
    verify_protected(root, checkpoint["protected"])
    return metadata


def write_checkpoint(input_path, output_dir, root, protected=None, budget=2000,
                     sections=None, include_text=False, edit_trigger=None, edit_keep=0,
                     soft_threshold=None, hard_threshold=None, usage_anchor=None,
                     usage_max_age=None, first_kept=None, resume=None):
    raw = read_input_file(input_path)
    return write_checkpoint_bytes(raw, output_dir, root, protected,
                                   budget, sections, include_text, edit_trigger, edit_keep,
                                   soft_threshold=soft_threshold, hard_threshold=hard_threshold,
                                   usage_anchor=usage_anchor, usage_max_age=usage_max_age,
                                   first_kept=first_kept, resume=resume)


def hook_summary(output_dir, metadata, root):
    root_resolved = Path(root).resolve()
    try:
        shown = Path(output_dir).resolve().relative_to(root_resolved).as_posix()
    except ValueError:
        shown = Path(output_dir).as_posix()
    protected = ", ".join(f"{row['path']}={row['sha256'][:12]}" for row in metadata.get("protected", []))
    return (
        "## Hachinosu deterministic checkpoint\n"
        f"- Saved outside the chat: `{shown}/checkpoint.md` (`checkpoint.json`, `tail.jsonl`).\n"
        f"- Source SHA-256: `{metadata['source_sha256']}`; normalized messages: "
        f"{metadata.get('normalized_messages', '?')}; cut index: {metadata['cut']} (pair-safe); "
        f"tail messages: {metadata.get('tail_messages', '?')}.\n"
        f"- Protected files (SHA-256 prefix): {protected or 'none'}.\n"
        f"- Mechanically extracted existing files: {metadata.get('extracted_identifiers', 0)} "
        "(full list in `checkpoint.md` §Exact identifiers).\n"
        "- Preserve exact file paths, commands, IDs, hashes, test results and the checkpoint path "
        "verbatim in the summary. Keep the current progress state: what was done, what is in "
        "progress and the exact next action, not just facts. Put anything unverified under "
        "`Unverified` as `не проверено`, never as a fact.\n"
    )


def _cli_thresholds(args):
    soft = args.soft_threshold
    hard = args.hard_threshold
    if args.budgets:
        derived = load_budget_thresholds(args.budgets)
        if soft is None:
            soft = derived["soft_threshold"]
        if hard is None:
            hard = derived["hard_threshold"]
    return soft, hard


def main(argv=None):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    checkpoint = sub.add_parser("checkpoint")
    checkpoint.add_argument("input")
    checkpoint.add_argument("output")
    checkpoint.add_argument("--root", default=".")
    checkpoint.add_argument("--protect", action="append", default=[])
    checkpoint.add_argument("--sections")
    checkpoint.add_argument("--budget", type=int, default=2000)
    checkpoint.add_argument("--include-text", action="store_true")
    checkpoint.add_argument("--edit-trigger", type=int)
    checkpoint.add_argument("--edit-keep", type=int, default=0)
    hook = sub.add_parser("hook")
    hook.add_argument("--root", default=".")
    hook.add_argument("--input", default="-")
    hook.add_argument("--output", required=True)
    hook.add_argument("--protect", action="append", default=[])
    hook.add_argument("--sections")
    hook.add_argument("--budget", type=int, default=2000)
    hook.add_argument("--edit-trigger", type=int)
    hook.add_argument("--edit-keep", type=int, default=0)
    edit = sub.add_parser("edit-context")
    edit.add_argument("--input", default="-")
    edit.add_argument("--placeholder")
    edit.add_argument("--keep", type=int)
    edit.add_argument("--json", action="store_true")
    for command in (checkpoint, hook, edit):
        command.add_argument("--soft-threshold", type=int)
        command.add_argument("--hard-threshold", type=int)
        command.add_argument("--usage-anchor")
        command.add_argument("--usage-max-age", type=int)
        command.add_argument("--first-kept", type=int)
        command.add_argument("--budgets")
    for command in (checkpoint, hook):
        command.add_argument("--resume")
    args = parser.parse_args(argv)
    try:
        if args.command == "edit-context":
            raw = _read_limited(sys.stdin.buffer, MAX_INPUT_BYTES) if args.input == "-" \
                else read_input_file(args.input)
            payload = json.loads(raw.decode("utf-8-sig"))
            soft_threshold, hard_threshold = _cli_thresholds(args)
            result = edit_context(
                payload,
                soft_threshold=soft_threshold,
                hard_threshold=hard_threshold,
                keep=args.keep,
                placeholder=args.placeholder,
                usage_anchor=parse_usage_anchor(args.usage_anchor),
                max_age_s=args.usage_max_age,
                first_kept=args.first_kept,
            )
        else:
            sections = None
            if args.sections:
                sections = json.loads(Path(args.sections).read_text(encoding="utf-8-sig"))
            protected = args.protect or None
            soft_threshold, hard_threshold = _cli_thresholds(args)
            usage_anchor = parse_usage_anchor(args.usage_anchor)
            if args.command == "checkpoint":
                result = write_checkpoint(
                    args.input, args.output, args.root, protected=protected,
                    budget=args.budget, sections=sections,
                    include_text=args.include_text,
                    edit_trigger=args.edit_trigger, edit_keep=args.edit_keep,
                    soft_threshold=soft_threshold, hard_threshold=hard_threshold,
                    usage_anchor=usage_anchor, usage_max_age=args.usage_max_age,
                    first_kept=args.first_kept, resume=args.resume)
            else:
                raw = _read_limited(sys.stdin.buffer, MAX_INPUT_BYTES) if args.input == "-" \
                    else read_input_file(args.input)
                metadata = write_checkpoint_bytes(
                    raw, args.output, args.root, protected=protected,
                    budget=args.budget, sections=sections,
                    edit_trigger=args.edit_trigger,
                    edit_keep=args.edit_keep,
                    soft_threshold=soft_threshold, hard_threshold=hard_threshold,
                    usage_anchor=usage_anchor, usage_max_age=args.usage_max_age,
                    first_kept=args.first_kept, resume=args.resume)
                result = {
                    "checkpoint": Path(args.output).as_posix(),
                    "summary": hook_summary(args.output, metadata, args.root),
                    "metadata": metadata,
                }
    except (OSError, TypeError, ValueError) as exc:
        print(f"compaction failed: {type(exc).__name__}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
