"""Small, reversible skill router. No executable model output."""
import json
import re
from pathlib import Path

CASES = json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))
GENERIC = {"работу", "задачу", "напиши", "проверь", "передай", "подготовь", "сделай", "покажи", "составь"}


def norm(s):
    return ' '.join(re.findall('[а-яёa-z0-9-]+', s.replace('‑', '-').replace('–', '-').replace('—', '-').replace('−', '-').lower()))


def validate(data, positive):
    if not isinstance(data, list) or not 1 <= len(data) <= 5:
        raise ValueError("invalid keyword count")
    result = []
    for item in data:
        if not isinstance(item, str) or not 5 <= len(item) <= 36 or norm(item) != item:
            raise ValueError("invalid phrase")
        if not any(item in norm(p).split(" ") or " "+item+" " in " "+norm(p)+" " for p in positive):
            raise ValueError("phrase outside training input")
        if item not in GENERIC and item not in result:
            result.append(item)
    if not result:
        raise ValueError("no specific phrases")
    return result


def matches(skill, text, phrases):
    return any(" "+term+" " in " "+norm(text)+" " for term in [skill, *phrases])


def grade(name, old, new, cases):
    result = {}
    for split, offset in (("held_in", 0), ("held_out", 2)):
        part = result[split] = {}
        for label, rules in (("baseline", old), ("candidate", new)):
            scores = {}
            for k in (offset, offset + 1):
                for i, prompt in enumerate(cases[name][k]):
                    scores[f"{k}-{i}"] = matches(name, prompt, rules) == (k == offset)
            for other, examples in cases.items():
                if other != name:
                    for i, prompt in enumerate(examples[offset]):
                        scores[f"{offset}-{other}-{i}"] = not matches(name, prompt, rules)
            part[label] = scores
    return result
