"""trace-check.py - валидация следов выполнения (JSONL) по схеме wiki\\observability.md.

Строка = раунд. Проверяются обязательные поля, типы и закрытые значения.
Использование: python tools\\trace-check.py [файл.jsonl ...]
По умолчанию - все state\\traces\\*.jsonl (нет файлов - код 0).
"""

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TRACES = ROOT / "state" / "traces"
HASH_RE = re.compile(r"^[0-9a-f]{64}$")

REQUIRED = {
    "ts": str,
    "session": str,
    "task": str,
    "round": int,
    "model": str,
    "tokens_in": int,
    "tokens_out": int,
    "gate": str,
    "outcome": str,
}
GATES = {"ok", "fail", "skip"}
OUTCOMES = {"continue", "done", "blocked", "budget"}
OPTIONAL_LISTS = {"skills_loaded", "skills_expected", "files_loaded", "files_examined"}
OPTIONAL_COUNTERS = {"cache_read_tokens", "cache_write_tokens"}
OPTIONAL_NUMBERS = {"cache_hit_ratio", "usd"}


def check_file(path):
    errors = []
    for no, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            errors.append(f"{path}:{no}: не JSON ({exc.msg})")
            continue
        if not isinstance(rec, dict):
            errors.append(f"{path}:{no}: не объект")
            continue
        for key, typ in REQUIRED.items():
            if key not in rec:
                errors.append(f"{path}:{no}: нет поля {key}")
            elif typ is int and (type(rec[key]) is not int or rec[key] < 0):
                errors.append(f"{path}:{no}: {key} должен быть int >= 0")
            elif typ is str and not isinstance(rec[key], str):
                errors.append(f"{path}:{no}: {key} должен быть строкой")
        for field, pattern in (("commit", r"[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?"),
                               ("harness_version", r"[0-9]+\.[0-9]+\.[0-9]+")):
            if field in rec and (not isinstance(rec[field], str) or not re.fullmatch(pattern, rec[field])):
                errors.append(f"{path}:{no}: invalid {field}")
        if "usage_known" in rec and type(rec["usage_known"]) is not bool:
            errors.append(f"{path}:{no}: usage_known must be boolean")
        for field in ("owner_returns", "spec_answers", "elapsed_ms", "tool_calls"):
            if field in rec and (type(rec[field]) is not int or rec[field] < 0):
                errors.append(f"{path}:{no}: invalid counter {field}")
        for field in OPTIONAL_COUNTERS:
            if field in rec and (type(rec[field]) is not int or rec[field] < 0):
                errors.append(f"{path}:{no}: invalid cache counter {field}")
        for field in OPTIONAL_NUMBERS:
            if field in rec and rec[field] is not None:
                value = rec[field]
                if type(value) not in (int, float) or isinstance(value, bool) or value < 0:
                    errors.append(f"{path}:{no}: invalid number {field}")
                elif field == "cache_hit_ratio" and value > 1:
                    errors.append(f"{path}:{no}: cache_hit_ratio must be 0..1")
        if "gate" in rec and (not isinstance(rec["gate"], str) or rec["gate"] not in GATES):
            errors.append(f"{path}:{no}: gate={rec['gate']!r} не из {sorted(GATES)}")
        if "outcome" in rec and (not isinstance(rec["outcome"], str) or rec["outcome"] not in OUTCOMES):
            errors.append(f"{path}:{no}: outcome={rec['outcome']!r} не из {sorted(OUTCOMES)}")
        for key in OPTIONAL_LISTS:
            if key in rec and not (isinstance(rec[key], list) and all(isinstance(x, str) for x in rec[key])):
                errors.append(f"{path}:{no}: {key} должен быть списком строк")
        if "skill_hashes" in rec:
            hashes = rec["skill_hashes"]
            if not isinstance(hashes, dict):
                errors.append(f"{path}:{no}: skill_hashes должен быть объектом")
            else:
                for key, value in hashes.items():
                    if not isinstance(key, str) or not key:
                        errors.append(f"{path}:{no}: skill_hashes: ключ должен быть непустой строкой")
                    elif not isinstance(value, str) or not HASH_RE.fullmatch(value):
                        errors.append(
                            f"{path}:{no}: skill_hashes[{key!r}] должен быть sha256 64 hex lowercase")
    return errors


def main(argv):
    files = [Path(a) for a in argv[1:]]
    if not files:
        files = sorted(TRACES.glob("*.jsonl")) if TRACES.exists() else []
    errors = []
    for path in files:
        if not path.exists():
            errors.append(f"{path}: файла нет")
            continue
        errors += check_file(path)
    for message in errors:
        print("FAIL: " + message)
    print(f"trace-check: файлов {len(files)}, ошибок {len(errors)}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
