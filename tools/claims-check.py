"""claims-check.py - машинная проверка утверждений в MD-документе.

Каждый path-подобный токен (``reports\\x.md``, ``wiki/intro.md:5``, ``plans/01.md``)
должен существовать в одном из корней. Код 0 - все существуют, 1 - есть промахи,
2 - ошибка аргументов.

Проверяются только токены, первый сегмент которых - известный корень
(``--prefixes`` или список по умолчанию): это отсекает слова через слэш
(``allow/ask/deny``), имена org/repo (``anthropics/skills``) и др.

Использование:
    python claims-check.py <файл.md> [--roots КОРЕНЬ ...] [--prefixes ИМЯ ...]

Корни по умолчанию — текущая папка и папка документа.
"""

import os
import re
import sys

DEFAULT_ROOTS = []
DEFAULT_PREFIXES = [
    "plans", "reports", "inputs", "tasks", "knowledge", "skills", "tools", "audit",
    "sessions", "prompts", "docs", "data", "crates", "wiki", "rules", "hooks",
    "scripts", "templates", "tests", "agents",
    "apps", "packages", "deploy", "harness", ".claude", ".githooks", ".github",
    "output", "scratch", "audits",
]

TOKEN = re.compile(r"(?<![.\w])(?:[A-Za-z]:[\\/])?\.?[A-Za-z0-9_\-][A-Za-z0-9_.\-]*(?:[\\/][A-Za-z0-9_.\-]+)+")
SKIP = re.compile(r"[*{}<>\$…]")
IGNORE_SEGMENTS = {
    "target", "obj", "bin", "node_modules", ".git", "dist", "build", "__pycache__",
    "logs", "tmp", "temp", "test-results", "coverage", "secrets", "shots",
}


def ignorable(tok: str) -> bool:
    if SKIP.search(tok):
        return True
    parts = re.split(r"[\\/]", tok.lower())
    return any(p in IGNORE_SEGMENTS for p in parts)


def exists_any(tok: str, roots: list[str], line=None) -> bool:
    rel = tok.replace("/", os.sep).replace("\\", os.sep).rstrip(".")
    if ".." in rel.split(os.sep):
        return False
    for root in roots:
        full = os.path.join(root, rel)
        if os.path.exists(full):
            if line is None:
                return True
            if os.path.isfile(full) and line > 0:
                with open(full, "rb") as f:
                    if any(i == line for i, _ in enumerate(f, 1)):
                        return True
            continue
        # Каталог без расширения - префикс (plans\02 -> plans\02-...md).
        last = rel.rsplit(os.sep, 1)[-1]
        if "." not in last and line is None and rel.split(os.sep)[0] == "plans":
            parent = os.path.dirname(full)
            if os.path.isdir(parent) and any(
                name.lower().startswith(last.lower()) for name in os.listdir(parent)
            ):
                return True
    return False


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("path")
    parser.add_argument("--roots", nargs="+", default=DEFAULT_ROOTS)
    parser.add_argument("--prefixes", nargs="+", default=DEFAULT_PREFIXES)
    args = parser.parse_args(argv)
    path = args.path
    roots = args.roots[:]
    prefixes = [p.lower() for p in args.prefixes]
    roots.insert(0, os.path.dirname(os.path.abspath(path)))
    roots.insert(0, os.getcwd())
    if not os.path.isfile(path):
        print(f"нет файла: {path}")
        return 2

    text = open(path, encoding="utf-8", errors="replace").read()
    seen: set[str] = set()
    misses: list[str] = []
    checked = 0
    for match in TOKEN.finditer(text):
        tok = match.group()
        number = re.match(r":(\d+)\b", text[match.end():match.end() + 16])
        line = int(number[1]) if number else None
        key = tok.lower() + (number[0] if number else "")
        if key in seen or ignorable(tok):
            continue
        first = re.sub(r"^[a-z]:", "", key).split("/")[0].split("\\")[0]
        if first not in prefixes:
            continue
        seen.add(key)
        checked += 1
        if not exists_any(tok, roots, line):
            misses.append(tok + (number[0] if number else ""))

    print(f"{path}: проверено {checked} ссылок, нет: {len(misses)}")
    for m in misses:
        print("  -", m)
    return 1 if misses else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
