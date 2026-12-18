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


def is_pair_boundary(messages, i):
    """Разрез перед messages[i] безопасен, если все tool call до этого закрыты результатом."""
    if i <= 0 or i >= len(messages):
        return True
    pending = set()
    for message in messages[:i]:
        pending.update(message.get("tool_calls") or [])
        if message.get("tool_call_id"):
            pending.discard(message["tool_call_id"])
    return not pending


def choose_cut(messages, budget):
    """Индекс начала сохраняемого хвоста: копим с конца до бюджета, затем отступаем до границы."""
    total, cut = 0, len(messages)
    for index in range(len(messages) - 1, -1, -1):
        total += estimate_tokens(str(messages[index]))
        if total > budget:
            break
        cut = index
    while cut > 0 and not is_pair_boundary(messages, cut):
        cut -= 1
    return cut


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
