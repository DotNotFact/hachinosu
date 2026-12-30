"""Pick one relevant Hachinosu skill by goal text and load it for a prompt."""
from pathlib import Path

from routing import CASES, GENERIC, matches, norm

STOP = {
    "это", "как", "для", "или", "при", "над", "под", "что", "чтобы", "если", "есть", "нужно",
    "сделай", "сделать", "покажи", "проверь", "напиши", "составь", "подготовь", "передай",
    "расскажи", "создай", "исправь", "нужен", "нужна", "перед", "после", "только",
    "проект", "задачу", "проекту", "задача", "работа", "работу", "сессию", "сессии",
    "the", "and", "for", "with", "from", "this", "that", "task", "work",
}


def _words(text):
    return [word for word in norm(text).split()
            if len(word) >= 4 and word not in STOP and word not in GENERIC]


def _skill_file(root, name):
    return Path(root) / "skills" / name / "SKILL.md"


def relevant_skill(root, goal, routes_map=None):
    text = goal or ""
    routes_map = routes_map or {}
    goal_words = set(norm(text).split())
    scores = []
    for name, cases in CASES.items():
        if not _skill_file(root, name).is_file():
            continue
        score = 0
        if matches(name, text, routes_map.get(name, [])):
            score += 3
        positive = []
        for index in (0, 2):
            if isinstance(cases[index], list):
                positive.extend(cases[index])
        for phrase in positive:
            score += sum(1 for word in set(_words(phrase)) if word in goal_words)
        if score:
            scores.append((score, name))
    if not scores:
        return None
    scores.sort(key=lambda item: (-item[0], item[1]))
    return _skill_file(root, scores[0][1])


def load_skill(root, goal, routes_map=None, limit=16000):
    path = relevant_skill(root, goal, routes_map)
    if path is None:
        return "", []
    raw = path.read_text(encoding="utf-8", errors="replace")
    text = raw[:limit]
    if len(raw) > limit:
        text += "\n[обрезано: полный SKILL.md в файле]"
    return (f"\nRelevant Hachinosu skill ({path.name}):\n{text}\n",
            [path.relative_to(Path(root)).as_posix()])
