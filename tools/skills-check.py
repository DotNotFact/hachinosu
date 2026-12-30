"""skills-check.py - проверка манифестов скиллов.

Frontmatter SKILL.md (между первыми ---):
  name: <имя>            обязателен, равен имени папки
  description: <текст>   обязателен
  resources:             необязателен: список файлов скилла (YAML-список или [a, b])
  provenance: <текст>    необязателен: откуда скилл

Ошибки -> код 1. Предупреждения (references/scripts/assets есть, а resources
не объявлены) печатаются, но гейт не валят: миграция постепенная.

--native проверяет только описания из SKILL.md. Обычная проверка также читает
границы из skills/boundaries.json для команды hachi skills <имя>.
Использование: python tools\\skills-check.py [--strict]
"""

import json
import re
import sys
from pathlib import Path

_TOOLS = str(Path(__file__).resolve().parent)
if _TOOLS not in sys.path:
    sys.path.insert(0, _TOOLS)

import skills_security

ROOT = Path(__file__).resolve().parents[1]


def parse_front(text):
    lines = text.splitlines()
    # Frontmatter - первый блок --- ... --- в начале файла; перед ним допустимы комментарии.
    start = next((i for i, line in enumerate(lines[:10]) if line.strip() == "---"), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return None
    data, key = {}, None
    for line in lines[start + 1:end]:
        if line.lstrip().startswith(":"):
            return None
        item = re.match(r"^\s+-\s+(.+)$", line)
        if item and key:
            if data.get(key) == "":
                data[key] = []
            if not isinstance(data.get(key), list):
                return None
            data[key].append(item.group(1).strip())
        elif ":" in line and not line.startswith(" "):
            key, value = line.split(":", 1)
            key, value = key.strip(), value.strip()
            if not key or key in data:
                return None
            if value.startswith("[") and value.endswith("]"):
                data[key] = [v.strip() for v in value[1:-1].split(",") if v.strip()]
            else:
                data[key] = value
        elif key and line.strip():
            if isinstance(data.get(key), list):
                return None
            data[key] = (data.get(key) or "") + " " + line.strip()
    return data


def main():
    strict = "--strict" in sys.argv[1:]
    native = "--native" in sys.argv[1:]
    catalog = ROOT / "skills/boundaries.json"
    extra = json.loads(catalog.read_text(encoding="utf-8")) if catalog.is_file() else {}
    if not isinstance(extra, dict) or not all(
        re.fullmatch(r"[a-z0-9][a-z0-9-]*", k) and (ROOT / "skills" / k / "SKILL.md").is_file()
        and type(v) is str and 18 <= len(v) <= 200 and re.match(r"^(Not for|Не использовать) .+", v)
        for k, v in extra.items()
    ):
        print("FAIL: invalid skill boundaries")
        return 1
    requested = sys.argv[2] if len(sys.argv) == 3 and sys.argv[1] == "--describe" else None
    errors, warnings, checked, no_anti = [], [], 0, []
    for skill in sorted((ROOT / "skills").iterdir()):
        if not skill.is_dir():
            continue
        skill_md = skill / "SKILL.md"
        if not skill_md.exists():
            errors.append(f"{skill.name}: нет SKILL.md")
            continue
        checked += 1
        front = parse_front(skill_md.read_text(encoding="utf-8", errors="replace"))
        if front is None:
            errors.append(f"{skill.name}: нет frontmatter")
            continue
        if front.get("name") != skill.name:
            errors.append(f"{skill.name}: name={front.get('name')!r} не совпадает с папкой")
        if not str(front.get("description") or "").strip():
            errors.append(f"{skill.name}: пустой description")
        resources = front.get("resources") or []
        if isinstance(resources, str):
            resources = [resources]
        for rel in resources:
            target = (skill / rel).resolve()
            if skill.resolve() not in target.parents:
                errors.append(f"{skill.name}: resource вне папки скилла: {rel}")
            elif not target.exists():
                errors.append(f"{skill.name}: resource не существует: {rel}")
        for folder in ("references", "scripts", "assets"):
            if (skill / folder).exists() and not any(
                Path(rel).parts[:1] == (folder,) for rel in resources
            ):
                warnings.append(f"{skill.name}: {folder} отсутствует в resources")
        from skill_text import normalize
        description = normalize(str(front.get("description") or ""))
        if not native and skill.name in extra:
            description += "\n" + extra[skill.name]
        if requested == skill.name:
            print(description)
            return 0
        if not re.search(r"Не использовать|Not for|Do not use|НЕ для", description, re.I):
            no_anti.append(skill.name)
    if requested:
        print("Unknown skill")
        return 2
    audit = skills_security.audit_skills(ROOT)
    for finding in audit["findings"]:
        message = f"{finding['rule']}: {finding['path']}:{finding['line']}: {finding['message']}"
        if finding["severity"] == "FAIL":
            errors.append(message)
        else:
            warnings.append(message)
    if no_anti:
        warnings.append(f"анти-триггер не найден у {len(no_anti)} скиллов (пример: {', '.join(no_anti[:5])})")
    for message in warnings:
        print("WARN: " + message)
    for message in errors:
        print("FAIL: " + message)
    print(f"skills-check: {checked} скиллов, ошибок {len(errors)}, предупреждений {len(warnings)}")
    if errors:
        return 1
    return 1 if strict and warnings else 0


if __name__ == "__main__":
    sys.exit(main())
