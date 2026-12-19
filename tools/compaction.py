"""compaction.py - эталонные примитивы компакции контекста (wiki\\long-running.md).

Контракт: фиксированные секции чекпойнта, порог с резервом, cut points только
на границах сообщений и никогда внутри пары tool call/result.

Использование как библиотеки:
    from compaction import threshold, choose_cut, render_checkpoint
"""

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
