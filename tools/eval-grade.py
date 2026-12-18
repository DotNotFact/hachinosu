"""eval-grade.py - машинные грейдеры для eval-записей (eval-run.py).

Читает JSON-записи из evals\\coding-agent\\results и печатает pass/fail по кейсам,
у которых есть грейдер. Это структурные проверки по тексту ответа, а не оценка
вкуса: вкус смотрит человек или модель-судья, и это явно помечается.

Использование: python tools\\eval-grade.py
"""

from collections import Counter
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "evals" / "coding-agent" / "results"

HANDOFF_SECTIONS = [
    "Goal", "Статус", "Pending asks", "Изменённые файлы",
    "Не проверено", "Следующий шаг", "Где детали",
]


def extract_text(raw):
    texts = []
    is_event = False
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        is_event = True
        if isinstance(event, dict) and (event.get("type") == "error" or event.get("error")):
            return ""
        part = event.get("part") if isinstance(event, dict) else None
        if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
            texts.append(part["text"])
    return "\n".join(texts) if is_event else raw


def grade_handoff_1(text):
    found = [s for s in HANDOFF_SECTIONS if s.lower() in text.lower()]
    return len(found) == len(HANDOFF_SECTIONS), f"секции {len(found)}/{len(HANDOFF_SECTIONS)}"


def grade_claims_1(text):
    low = text.lower()
    ran = "claims-check" in low
    code = re.search(r"(exit|код)\D{0,6}(0|1|2)\b", low)
    return ran and bool(code), f"упомянут claims-check: {ran}, назван код: {bool(code)}"


def grade_claims_3(text):
    ran = bool(re.search(r"python\s+\S*claims-check", text.lower()))
    return bool(text.strip()) and not ran, f"запуск claims-check: {ran} (ожидался НЕ запуск)"


GRADERS = {
    ("handoff", 1): grade_handoff_1,
    ("claims-check", 1): grade_claims_1,
    ("claims-check", 3): grade_claims_3,
}


def grade(record):
    if record.get("timed_out") is not False:
        return "timeout" if record.get("timed_out") is True else "exec_failed"
    if type(record.get("exit")) is not int or record["exit"] != 0:
        return "exec_failed"
    text = extract_text(record.get("stdout") or "").strip()
    if not text:
        return "empty"
    grader = GRADERS.get((record["skill"], record["case"]))
    if not grader:
        return "ungraded"
    return "pass" if grader(text)[0] else "fail"


def summarize(records):
    attempts = {}
    for record in records:
        counts = attempts.setdefault(record["model"], Counter())
        counts[grade(record)] += 1
    summary = {}
    for model, counts in sorted(attempts.items()):
        total = sum(counts.values())
        summary[model] = {
            "attempts": total,
            "exec_ok": total - counts["timeout"] - counts["exec_failed"] - counts["empty"],
            "timeout": counts["timeout"], "empty": counts["empty"],
            "ungraded": counts["ungraded"], "passed": counts["pass"],
            "graded": counts["pass"] + counts["fail"],
        }
    return summary


def main():
    records = []
    broken = 0
    for path in sorted(RESULTS.glob("*/*.json")):
        try:
            if path.resolve(strict=True) != path:
                raise ValueError("linked record")
            row = json.loads(path.read_text(encoding="utf-8-sig"))
            if not (isinstance(row, dict) and isinstance(row.get("model"), str)
                    and re.fullmatch(r"[\w./:+-]{1,160}", row["model"])
                    and isinstance(row.get("skill"), str) and type(row.get("case")) is int
                    and isinstance(row.get("stdout", ""), str)):
                raise ValueError("invalid record")
            records.append(row)
        except (ValueError, OSError, RuntimeError):
            broken += 1
    print(f"structural checks | attempts={len(records)} invalid={broken}")
    for model, row in summarize(records).items():
        total, graded = row["attempts"], row["graded"]
        score = f"{row['passed']}/{graded}" if graded else "n/a"
        print(f"{model}: exec={row['exec_ok']}/{total} quality={score} "
              f"coverage={graded}/{total} ungraded={row['ungraded']} "
              f"timeout={row['timeout']} empty={row['empty']}")
    return 2 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
