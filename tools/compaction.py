"""compaction.py - эталонные примитивы компакции контекста (wiki\\long-running.md).

Контракт: фиксированные секции чекпойнта, порог с резервом, cut points только
на границах сообщений и никогда внутри пары tool call/result.

Использование как библиотеки:
    from compaction import threshold, choose_cut, render_checkpoint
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


def choose_cut(messages, budget):
    """Индекс начала сохраняемого хвоста: копим с конца до бюджета, затем отступаем до границы."""
    total, cut = 0, len(messages)
    for index in range(len(messages) - 1, -1, -1):
        total += estimate_tokens(str(messages[index]))
        if total > budget:
            break
        cut = index
    return _last_boundary(messages, cut)


def edit_tool_results(messages, trigger, keep, placeholder="[tool output omitted]"):
    """Replace old tool results with a placeholder once the transcript exceeds trigger tokens.
    Keeps the last `keep` tool results and never removes messages, so tool call/result
    pairs stay intact."""
    if type(trigger) is not int or trigger < 0:
        raise ValueError("invalid trigger")
    if type(keep) is not int or keep < 0:
        raise ValueError("invalid keep")
    if not isinstance(placeholder, str) or not placeholder:
        raise ValueError("invalid placeholder")
    result = [dict(message) for message in messages]
    if sum(estimate_tokens(str(message)) for message in result) <= trigger:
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


def build_checkpoint(messages, sections, root, protected=None, budget=2000):
    if not isinstance(messages, list) or not all(isinstance(message, dict) for message in messages):
        raise ValueError("expected normalized messages")
    if not isinstance(budget, int) or isinstance(budget, bool) or budget < 0:
        raise ValueError("invalid budget")
    snapshots = snapshot_protected(root, _resolve_protected(root, protected))
    cut = choose_cut(messages, budget)
    checkpoint = {
        "schema": 1,
        "sections": _sections(sections),
        "protected": snapshots,
        "cut": cut,
        "tail": messages[cut:],
    }
    verify_protected(root, snapshots)
    return checkpoint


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
                            sections=None, include_text=False, edit_trigger=None, edit_keep=0):
    if not isinstance(raw, (bytes, bytearray)):
        raise ValueError("expected bytes")
    raw = bytes(raw)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("input too large")
    data = json.loads(raw.decode("utf-8-sig"))
    full_messages = normalize_messages(data, include_text=True)
    if edit_trigger is not None:
        full_messages = edit_tool_results(full_messages, edit_trigger, edit_keep)
    messages = full_messages if include_text else [_redact(item, False) for item in full_messages]
    base_sections = _sections(sections)
    identifiers = extract_identifiers(full_messages, root)
    if not base_sections.get("Exact identifiers") and identifiers:
        base_sections["Exact identifiers"] = identifiers
    checkpoint = build_checkpoint(messages, base_sections, root, protected, budget)
    output = Path(output_dir)
    if output.exists():
        raise ValueError("output already exists")
    output.mkdir(parents=True)
    metadata = {key: value for key, value in checkpoint.items() if key != "tail"}
    metadata.update({
        "created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "tail_file": "tail.jsonl",
        "include_text": include_text,
        "normalized_messages": len(messages),
        "tail_messages": len(checkpoint["tail"]),
        "extracted_identifiers": len(identifiers),
    })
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
                     sections=None, include_text=False, edit_trigger=None, edit_keep=0):
    raw = read_input_file(input_path)
    return write_checkpoint_bytes(raw, output_dir, root, protected,
                                   budget, sections, include_text, edit_trigger, edit_keep)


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
    args = parser.parse_args(argv)
    try:
        sections = None
        if args.sections:
            sections = json.loads(Path(args.sections).read_text(encoding="utf-8-sig"))
        protected = args.protect or None
        if args.command == "checkpoint":
            result = write_checkpoint(args.input, args.output, args.root, protected=protected,
                                       budget=args.budget, sections=sections,
                                       include_text=args.include_text,
                                       edit_trigger=args.edit_trigger, edit_keep=args.edit_keep)
        else:
            raw = _read_limited(sys.stdin.buffer, MAX_INPUT_BYTES) if args.input == "-" \
                else read_input_file(args.input)
            metadata = write_checkpoint_bytes(raw, args.output, args.root, protected=protected,
                                               budget=args.budget, sections=sections,
                                               edit_trigger=args.edit_trigger,
                                               edit_keep=args.edit_keep)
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
