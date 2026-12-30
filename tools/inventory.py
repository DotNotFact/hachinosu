"""inventory.py - единый машинный отчёт инвентаря Hachinosu.

Считает скиллы, eval-наборы, роли, правила, wiki-страницы, домены,
команды `hachi`, инструменты, тесты и тестовые методы (AST).
Сверяет фактические счётчики со строкой README.md:
  **Сейчас: N скиллов · N eval-наборов · N ролей агентов · N правила · N страниц wiki.**
и, если таблица реестра скиллов разбирается надёжно, сверяет
`skills/README.md` с файловой системой.

CLI:
  python tools\\inventory.py [--root DIR] [--json]
Exit: 0 всё совпадает, 1 расхождение или нет строки в README, 2 ошибка входа.
"""
import argparse
import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

README_FIELDS = ("skills", "evals", "agents", "rules", "wiki")
README_LINE_RE = re.compile(
    r"^\*\*Сейчас:\s*(\d+)\s+скиллов\s*·\s*(\d+)\s+eval-наборов\s*·\s*"
    r"(\d+)\s+ролей агентов\s*·\s*(\d+)\s+правила\s*·\s*(\d+)\s+страницы wiki\.\*\*",
    re.MULTILINE,
)
PUBLIC_README_LINE_RE = re.compile(
    r"^\*\*(\d+)\s+skills\s*·\s*(\d+)\s+eval sets\s*·\s*"
    r"(\d+)\s+specialist roles\s*\+\s*worker\s*·\s*(\d+)\s+rule documents\.\*\*",
    re.MULTILINE,
)
HACHI_HELP_RE = re.compile(r"'help'\s*\{(.*?)(?=\n\s*default\s*\{|\Z)", re.DOTALL)
HACHI_CMD_RE = re.compile(r"\bhachi\s+([a-z][a-z0-9-]*)\b")
REGISTRY_HEADING_RE = re.compile(r"^##\s+Реестр(?:\s*\((\d+)\s+скиллов\))?\s*$")
REGISTRY_NAME_RE = re.compile(r"^\|\s*`([^`]+)`\s*\|")


def _relative(path, root):
    return path.relative_to(root).as_posix()


def _file_list(root, pattern):
    return [path for path in sorted(root.glob(pattern)) if path.is_file()]


def collect_tools(root):
    tools_dir = root / "tools"
    if not tools_dir.is_dir():
        return []
    result = []
    for path in sorted(tools_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if "__pycache__" in rel.parts or path.suffix in (".pyc", ".pyo"):
            continue
        result.append(rel.as_posix())
    return result


def collect_hachi_commands(root):
    script = root / "tools" / "hachi.ps1"
    if not script.is_file():
        return []
    text = script.read_text(encoding="utf-8", errors="replace")
    match = HACHI_HELP_RE.search(text)
    if match is None:
        return []
    commands = []
    for name in HACHI_CMD_RE.findall(match.group(1)):
        if name not in commands:
            commands.append(name)
    return commands


def count_test_methods(root):
    """Count test* methods in unittest.TestCase classes (including subclasses)."""
    by_file = {}
    unparsed = []
    for path in sorted((root / "tests").glob("test_*.py")):
        if not path.is_file():
            continue
        rel = _relative(path, root)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            by_file[rel] = 0
            unparsed.append({"path": rel, "error": f"{type(exc).__name__}: {exc}"})
            continue
        classes = {}
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            bases = [ast.unparse(base).split(".")[-1] for base in node.bases]
            methods = sum(
                1 for item in node.body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                and item.name.startswith("test")
            )
            classes[node.name] = (bases, methods)

        def is_test_case(name, seen=()):
            if name in seen or name not in classes:
                return False
            bases, _ = classes[name]
            for base in bases:
                if base == "TestCase" or is_test_case(base, seen + (name,)):
                    return True
            return False

        by_file[rel] = sum(
            methods for name, (_, methods) in classes.items() if is_test_case(name)
        )
    return {"total": sum(by_file.values()), "by_file": by_file, "unparsed": unparsed}


def compare_readme(root, counts):
    path = root / "README.md"
    result = {
        "path": "README.md",
        "status": "missing_line",
        "ok": False,
        "line": None,
        "expected": {},
        "mismatches": [],
        "reason": None,
    }
    if not path.is_file():
        result["status"] = "missing_file"
        result["reason"] = "README.md not found"
        return result
    text = path.read_text(encoding="utf-8", errors="replace")
    match = README_LINE_RE.search(text)
    fields = README_FIELDS
    if match is not None:
        expected = {key: int(value) for key, value in zip(README_FIELDS, match.groups())}
    else:
        match = PUBLIC_README_LINE_RE.search(text)
        if match is None:
            result["reason"] = "declared counter line not found in README.md"
            return result
        # Public kit README: "N skills · N eval sets · N specialist roles + worker · N rule documents."
        skills_n, evals_n, roles_n, rules_n = (int(value) for value in match.groups())
        expected = {"skills": skills_n, "evals": evals_n, "agents": roles_n + 1,
                    "rules": rules_n}
        fields = ("skills", "evals", "agents", "rules")
    result["line"] = match.group(0)
    result["expected"] = expected
    mismatches = [
        {"kind": "count", "name": key, "readme": expected[key], "actual": counts[key]}
        for key in fields
        if expected[key] != counts[key]
    ]
    result["mismatches"] = mismatches
    result["status"] = "ok" if not mismatches else "mismatch"
    result["ok"] = not mismatches
    return result


def check_skills_registry(root, skill_names):
    result = {
        "path": "skills/README.md",
        "checked": False,
        "status": "not_checked",
        "reason": None,
        "heading_count": None,
        "rows": 0,
        "missing": [],
        "extra": [],
        "malformed": [],
        "mismatches": [],
    }
    path = root / "skills" / "README.md"
    if not path.is_file():
        result["reason"] = "skills/README.md not found"
        return result
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    start = None
    heading_count = None
    for index, line in enumerate(lines):
        match = REGISTRY_HEADING_RE.match(line.strip())
        if match:
            start = index
            if match.group(1) is not None:
                heading_count = int(match.group(1))
            break
    if start is None:
        result["reason"] = "registry section '## Реестр' not found"
        return result
    registry_names = []
    malformed = []
    for line in lines[start + 1:]:
        if line.startswith("## "):
            break
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if not cells or all(set(cell) <= set("-: ") for cell in cells):
            continue
        if cells[0] == "Скилл":
            continue
        match = REGISTRY_NAME_RE.match(stripped)
        if not match:
            continue
        name = match.group(1)
        expected_eval = f"`skills\\{name}\\evals.md`"
        actual_eval = cells[2].replace("/", "\\") if len(cells) == 3 else None
        if actual_eval != expected_eval:
            malformed.append(
                f"{name}: expected {expected_eval}, got {actual_eval!r}"
            )
            continue
        if name in registry_names:
            malformed.append(f"{name}: duplicate row")
            continue
        registry_names.append(name)
    if not registry_names:
        result["reason"] = "registry table has no parseable rows"
        return result
    if malformed:
        result["malformed"] = malformed
        result["reason"] = "registry table has malformed rows: " + "; ".join(malformed[:3])
        return result
    filesystem = set(skill_names)
    registered = set(registry_names)
    missing = sorted(filesystem - registered)
    extra = sorted(registered - filesystem)
    result["checked"] = True
    result["heading_count"] = heading_count
    result["rows"] = len(registry_names)
    result["missing"] = missing
    result["extra"] = extra
    mismatches = []
    if heading_count is not None and heading_count != len(filesystem):
        mismatches.append({
            "kind": "skills_registry_heading",
            "registry": heading_count,
            "actual": len(filesystem),
        })
    for name in missing:
        mismatches.append({"kind": "skills_registry_missing", "skill": name})
    for name in extra:
        mismatches.append({"kind": "skills_registry_extra", "skill": name})
    result["mismatches"] = mismatches
    result["status"] = "ok" if not mismatches else "mismatch"
    return result


def collect_inventory(root):
    root = Path(root)
    if not root.exists():
        raise FileNotFoundError(f"root not found: {root}")
    if not root.is_dir():
        raise NotADirectoryError(f"root is not a directory: {root}")
    root = root.resolve()
    skill_files = [_relative(path, root) for path in _file_list(root, "skills/*/SKILL.md")]
    eval_files = [_relative(path, root) for path in _file_list(root, "skills/*/evals.md")]
    agent_files = [_relative(path, root) for path in _file_list(root, "agents/*.md")]
    rule_files = [_relative(path, root) for path in _file_list(root, "rules/**/*.md")]
    wiki_files = [_relative(path, root) for path in _file_list(root, "wiki/*.md")]
    domain_files = [_relative(path, root) for path in _file_list(root, "domains/*.md")]
    hachi_commands = collect_hachi_commands(root)
    tool_files = collect_tools(root)
    test_files = [_relative(path, root) for path in _file_list(root, "tests/test_*.py")]
    test_methods = count_test_methods(root)
    skill_names = sorted(Path(rel).parts[1] for rel in skill_files)
    counts = {
        "skills": len(skill_files),
        "evals": len(eval_files),
        "agents": len(agent_files),
        "rules": len(rule_files),
        "wiki": len(wiki_files),
        "domains": len(domain_files),
        "hachi_commands": len(hachi_commands),
        "tools": len(tool_files),
        "tests": len(test_files),
        "test_methods": test_methods["total"],
    }
    readme = compare_readme(root, counts)
    registry = check_skills_registry(root, skill_names)
    mismatches = []
    if not readme["ok"]:
        if readme["status"] in ("missing_file", "missing_line"):
            mismatches.append({
                "kind": "readme_counter_line_missing",
                "detail": readme.get("reason") or readme["status"],
            })
        else:
            mismatches.extend(readme["mismatches"])
    mismatches.extend(registry.get("mismatches", []))
    return {
        "schema": 1,
        "root": str(root),
        "ok": not mismatches,
        "counts": counts,
        "readme": readme,
        "skills_registry": registry,
        "mismatches": mismatches,
        "test_methods": test_methods,
        "items": {
            "skills": skill_names,
            "evals": eval_files,
            "agents": agent_files,
            "rules": rule_files,
            "wiki": wiki_files,
            "domains": domain_files,
            "hachi_commands": hachi_commands,
            "tools": tool_files,
            "tests": test_files,
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)
    try:
        report = collect_inventory(args.root)
    except (OSError, ValueError) as exc:
        print(f"inventory: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        if report["ok"]:
            print("inventory: OK")
        else:
            print(f"inventory: mismatch ({len(report['mismatches'])})")
            for item in report["mismatches"]:
                if item.get("kind") == "count":
                    print(f"  - {item['name']}: README {item['readme']} != actual {item['actual']}")
                elif item.get("kind") == "readme_counter_line_missing":
                    print(f"  - readme: {item.get('detail')}")
                elif "skill" in item:
                    print(f"  - {item['kind']}: {item['skill']}")
                else:
                    print(f"  - {item['kind']}: {item}")
        counts = report["counts"]
        print(
            "  " + " ".join(f"{key}={value}" for key, value in counts.items())
        )
        print(f"  readme: {report['readme']['status']}")
        registry = report["skills_registry"]
        suffix = f" ({registry['reason']})" if registry.get("reason") else ""
        print(f"  skills_registry: {registry['status']}{suffix}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
