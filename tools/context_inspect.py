"""context_inspect.py - инспекция контекста OpenCode export (CLI-эквивалент /context).

Вход: JSON OpenCode export в обоих форматах, которые разбирает
tools/compaction.py::normalize_messages (info/parts и плоские сообщения
OpenCode v2.6.7), а также обычный список сообщений role/content.
Вывод: число сообщений, оценка токенов, текущий cut/tail по бюджету,
секции чекпойнта, число tool-выводов. `--json` - машиночитаемый вывод.
`--write-transcript <файл>` сохраняет нормализованную редактируемую
запись диалога в НОВЫЙ файл (режим x; исходник и существующие файлы не
перезаписываются).

Использование:
    python tools\\context_inspect.py session.json
    python tools\\context_inspect.py session.json --json
    python tools\\context_inspect.py session.json --write-transcript transcript.json
"""

import argparse
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = Path(__file__).resolve().parent
DEFAULT_BUDGET = 2000


def _load_compaction():
    spec = importlib.util.spec_from_file_location("hachinosu_compaction", TOOLS / "compaction.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


compaction = _load_compaction()


def detect_format(data):
    messages = data if isinstance(data, list) else (
        data.get("messages") if isinstance(data, dict) else None)
    if not isinstance(messages, list):
        return "unknown"
    if any(isinstance(item, dict) and "parts" in item for item in messages):
        return "opencode-parts"
    if any(isinstance(item, dict) and "type" in item and "role" not in item for item in messages):
        return "opencode-flat"
    return "messages"


def read_export(path):
    raw = compaction.read_input_file(path)
    return json.loads(raw.decode("utf-8-sig"))


def estimate_messages_tokens(messages):
    return sum(compaction.estimate_tokens(str(message)) for message in messages)


def inspect_messages(messages, budget=DEFAULT_BUDGET, window=None, reserve=None):
    if type(budget) is not int or budget < 0:
        raise ValueError("budget must be int >= 0")
    if window is not None and (type(window) is not int or window < 1):
        raise ValueError("window must be int >= 1")
    if reserve is not None and (type(reserve) is not int or reserve < 0):
        raise ValueError("reserve must be int >= 0")
    if reserve is not None and window is None:
        raise ValueError("--reserve requires --window")
    if window is not None and reserve is not None and reserve > window:
        raise ValueError("reserve must be <= window")
    tokens = estimate_messages_tokens(messages)
    cut = compaction.choose_cut(messages, budget)
    tail = messages[cut:]
    roles = {}
    for message in messages:
        role = message.get("role", "unknown")
        roles[role] = roles.get(role, 0) + 1
    threshold = compaction.threshold(window, reserve or 0) if window is not None else None
    return {
        "messages": len(messages),
        "tokens": tokens,
        "tokens_estimate": tokens,
        "budget": budget,
        "cut": cut,
        "tail": len(tail),
        "tail_tokens": estimate_messages_tokens(tail),
        "pair_boundary": compaction.is_pair_boundary(messages, cut),
        "threshold": threshold,
        "would_compact": (tokens > threshold) if threshold is not None else None,
        "sections": list(compaction.SECTIONS),
        "tool_outputs": sum(1 for message in messages if message.get("role") == "tool"),
        "tool_calls": sum(1 for message in messages if message.get("tool_calls")),
        "roles": dict(sorted(roles.items())),
    }


def inspect_export(data, budget=DEFAULT_BUDGET, window=None, reserve=None):
    messages = compaction.normalize_messages(data, include_text=True)
    result = inspect_messages(messages, budget, window, reserve)
    result["format"] = detect_format(data)
    return result


def _serialize_transcript(messages, suffix):
    if suffix.lower() == ".jsonl":
        return "".join(json.dumps(message, ensure_ascii=False) + "\n" for message in messages)
    return json.dumps(messages, ensure_ascii=False, indent=2) + "\n"


def write_transcript(source, output, messages):
    """Write the normalized editable transcript to a NEW file (mode x)."""
    source_path = Path(source).resolve(strict=False) if source is not None else None
    out = Path(output)
    resolved = out.resolve(strict=False)
    if source_path is not None and resolved == source_path:
        raise ValueError("refusing to overwrite source export")
    if out.exists() and source_path is not None:
        try:
            if out.samefile(source_path):
                raise ValueError("refusing to overwrite source export")
        except OSError as exc:
            print(f"context_inspect: cannot compare files: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
    out.parent.mkdir(parents=True, exist_ok=True)
    text = _serialize_transcript(messages, out.suffix)
    with out.open("x", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    return out


def format_report(result, source=None, transcript=None):
    lines = []
    if source is not None:
        lines.append(f"source: {Path(source).as_posix()}")
    lines.extend([
        f"format: {result.get('format', 'unknown')}",
        f"messages: {result['messages']}",
        f"tokens: {result['tokens']} (оценка)",
        f"budget: {result['budget']} · cut: {result['cut']} · tail: {result['tail']} "
        f"· tail_tokens: {result['tail_tokens']} · pair_boundary: {result['pair_boundary']}",
        f"threshold: {result['threshold'] if result['threshold'] is not None else 'unknown'} "
        f"· would_compact: {result['would_compact'] if result['would_compact'] is not None else 'unknown'}",
        "sections: " + ", ".join(result["sections"]),
        f"tool_outputs: {result['tool_outputs']} · tool_calls: {result['tool_calls']}",
        "roles: " + ", ".join(f"{role}={count}" for role, count in result["roles"].items()),
    ])
    if transcript is not None:
        lines.append(f"transcript: {transcript}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("export")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--write-transcript", metavar="FILE")
    parser.add_argument("--budget", type=int, default=DEFAULT_BUDGET,
                        help="token budget kept in tail (default 2000)")
    parser.add_argument("--window", type=int,
                        help="explicit context window for threshold calculation")
    parser.add_argument("--reserve", type=int,
                        help="output reserve for threshold (requires --window)")
    args = parser.parse_args(argv)
    try:
        data = read_export(args.export)
        messages = compaction.normalize_messages(data, include_text=True)
        result = inspect_messages(messages, args.budget, args.window, args.reserve)
        result["format"] = detect_format(data)
        transcript = None
        if args.write_transcript:
            path = write_transcript(args.export, args.write_transcript, messages)
            transcript = path.as_posix()
        if args.json:
            payload = dict(result)
            payload["source"] = Path(args.export).as_posix()
            payload["transcript"] = transcript
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(format_report(result, args.export, transcript))
        return 0
    except (OSError, TypeError, ValueError) as exc:
        print(f"context_inspect failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
