"""eval-catalog.py - EVAL_CATALOG.md из skills\\<имя>\\evals.md.

Числа - количество кейсов, а не pass-rate: pass-rate появится после реальных
прогонов моделями (skills\\eval-runner).

Использование: python tools\\eval-catalog.py [выходной-файл]
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "EVAL_CATALOG.md"
CASE = re.compile(r"^###\s+Кейс\s+(\d+)\s*:\s*(.+)$")


def collect():
    rows = []
    for skill in sorted((ROOT / "skills").iterdir()):
        if not skill.is_dir():
            continue
        evals = skill / "evals.md"
        if not evals.exists():
            rows.append((skill.name, [], False))
            continue
        cases = [
            m.group(2).strip()
            for line in evals.read_text(encoding="utf-8", errors="replace").splitlines()
            if (m := CASE.match(line.strip()))
        ]
        rows.append((skill.name, cases, True))
    return rows


def render(rows):
    total = sum(len(cases) for _, cases, _ in rows)
    lines = [
        "# EVAL_CATALOG",
        "",
        "Генерируется: `python tools\\eval-catalog.py`. Руками не править.",
        "Числа - количество кейсов в `skills\\<имя>\\evals.md`; pass-rate появится после",
        "реальных прогонов моделями (`skills\\eval-runner`).",
        "",
        "| скилл | кейсов | кейсы |",
        "|---|---|---|",
    ]
    for name, cases, has_file in rows:
        if not has_file:
            cell = "НЕТ ФАЙЛА"
        elif cases:
            shown = ", ".join(c.replace("|", "\\|") for c in cases[:4])
            cell = shown + (" ..." if len(cases) > 4 else "")
        else:
            cell = "-"
        lines.append(f"| `{name}` | {len(cases)} | {cell} |")
    lines += ["", f"Итого: {len(rows)} скиллов, {total} кейсов."]
    return "\n".join(lines) + "\n"


def main(argv):
    out = Path(argv[1]) if len(argv) > 1 else OUT
    out.write_bytes(render(collect()).encode("utf-8"))
    print(f"eval-catalog: {out} готов")


if __name__ == "__main__":
    main(sys.argv)
