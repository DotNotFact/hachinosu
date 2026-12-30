"""Build a compact review brief for a frontier model.

The brief lists what was implemented between a base commit and HEAD,
which tests cover each changed module, the evidence commands to re-run
and the review protocol: verify and attack claims, never re-implement.

CLI:
  python tools\\frontier_brief.py [--root DIR] [--base COMMIT]
      [--out FILE] [--done-marker 25.12] [--json]

Defaults:
  --base   parent of the first commit made today (or HEAD if none)
  --out    <root>/state/audits/frontier-review-brief.md
Exit: 0 ok, 1 nothing to review (base == HEAD), 2 input or git error
(including base that is not an ancestor of HEAD).
"""
import argparse
import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

EVIDENCE_COMMANDS = [
    ("python -B -m unittest discover -s tests -q",
     "Ran <N> tests ... OK (skipped=<K>), exit 0"),
    ("pwsh -NoProfile -File verify.ps1",
     "verify: OK, exit 0 (unit + 56 domain checks)"),
    ("python -B -X utf8 scripts\\re-pin.py --check",
     "in sync: manifest <N> files, pack <N> files, exit 0"),
    ("python -B -X utf8 tools\\affected.py --base <base> --json",
     'mode "affected" и список затронутых test_modules, exit 0'),
    ("python -B -X utf8 tools\\inventory.py --json",
     "counts и readme.status=ok, exit 0"),
    ("python -B -X utf8 tools\\slop_gate.py <base>",
     '{"base": "...", "findings": []}, exit 0'),
    ("python -B -X utf8 tools\\style_gate.py --root . --base <base> --baseline tools\\style-baseline.json --json",
     'findings: [], exit 0'),
    ("python -B -X utf8 tools\\approval-scan.py tools scripts hooks tests install.ps1 templates\\starter",
     "находок HIGH 0, exit 0"),
    ("python -B -X utf8 tools\\prompt_surface.py --check",
     "prompt-surface: in sync (6 surfaces), exit 0"),
]


def _child_env():
    blocked = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX",
               "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"}
    return {key: value for key, value in os.environ.items() if key.upper() not in blocked}


def git(root, *args):
    proc = subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotepath=false", *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        shell=False, check=False, env=_child_env())
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout).strip() or f"git exited {proc.returncode}")
    return proc.stdout


def load_perpetual_tools(root=None):
    path = ROOT / "tools" / "perpetual.py"
    spec = importlib.util.spec_from_file_location("_frontier_perpetual", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_affected_tools(root=None):
    path = ROOT / "tools" / "affected.py"
    tools_dir = str(path.parent)
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    spec = importlib.util.spec_from_file_location("_frontier_affected", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def commit_info(root, ref):
    out = git(root, "show", "-s", "--format=%H%x00%ci%x00%s", ref)
    sha, date, subject = out.rstrip("\n").split("\x00", 2)
    return {"sha": sha, "date": date, "subject": subject}


def default_base(root):
    today = datetime.now().strftime("%Y-%m-%d")
    shas = [line.strip() for line in git(
        root, "log", "--reverse", "--format=%H", f"--since={today}T00:00:00").splitlines()
        if line.strip()]
    head = commit_info(root, "HEAD")
    if not shas:
        return head["sha"], head["sha"]
    try:
        parent = git(root, "rev-parse", "--verify", shas[0] + "^").strip()
    except RuntimeError:
        parent = shas[0]
    return shas[0], parent


def parse_backlog_rows(root):
    path = Path(root) / "wiki" / "backlog.md"
    if not path.is_file():
        return []
    try:
        perpetual = load_perpetual_tools(root)
        return perpetual.parse_backlog(path.read_text(encoding="utf-8"))
    except (OSError, RuntimeError, SyntaxError, AttributeError):
        rows = []
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("| ") and line.split(" | ")[0][2:].strip().isdigit():
                cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
                if len(cells) >= 4:
                    rows.append({"n": int(cells[0]), "title": cells[1],
                                 "status": cells[2], "next": cells[3]})
        return rows


def changed_files(root, base, head):
    out = git(root, "diff", "--numstat", "--find-renames", f"{base}..{head}")
    files = []
    for line in out.splitlines():
        if not line.strip():
            continue
        added, deleted, name = line.split("\t", 2)
        renamed_from = None
        if " => " in name:
            # git numstat с --find-renames печатает переименование как
            # "старый => новый" одним полем; в графе существует новый путь,
            # старый берём для отображения (№127, P2).
            old_part, new_part = name.split(" => ", 1)
            renamed_from = old_part.strip() or None
            name = new_part.strip()
        files.append({
            "path": name,
            "renamed_from": renamed_from,
            "added": int(added) if added.isdigit() else None,
            "deleted": int(deleted) if deleted.isdigit() else None,
        })
    return files


def test_map(root, changed_paths):
    """Map each changed local code file to the test modules that depend on it."""
    affected = load_affected_tools(root)
    scans = affected.build_graph(root)
    tests = affected.test_files(root)
    closures = {}
    for test in tests:
        seen = set()
        stack = [test]
        while stack:
            current = stack.pop()
            scan = scans.get(current)
            if scan is None:
                continue
            for dep in scan.deps:
                if dep not in seen:
                    seen.add(dep)
                    stack.append(dep)
        closures[test] = seen
    changed = set(changed_paths)
    mapping = {}
    for path in sorted(changed):
        if not path.endswith(".py") or not path.startswith(("tools/", "scripts/")):
            continue
        covering = sorted(test for test, deps in closures.items()
                           if path in deps or test == path)
        mapping[path] = covering
    return mapping


def collect(root, base=None, done_marker="25.12"):
    root = Path(root).resolve()
    head = commit_info(root, "HEAD")
    if base:
        base_commit = commit_info(root, base)
        resolved_base = base_commit["sha"]
    else:
        _, resolved_base = default_base(root)
        base_commit = commit_info(root, resolved_base)
    if resolved_base != head["sha"]:
        # База должна быть предком HEAD: иначе диапазон base..HEAD бессмысленен
        # (потомок/посторонний коммит дал бы пустой бриф и затёр бы хороший).
        try:
            git(root, "merge-base", "--is-ancestor", resolved_base, head["sha"])
        except RuntimeError as exc:
            raise ValueError(
                f"base {resolved_base[:12]} не является предком HEAD "
                f"(диапазон base..HEAD бессмысленен): {exc}") from exc
    commits = [line for line in git(
        root, "log", "--reverse", "--format=%h %s", f"{resolved_base}..{head['sha']}").splitlines()
        if line.strip()]
    files = changed_files(root, resolved_base, head["sha"])
    rows = parse_backlog_rows(root)
    closed = [{"n": row["n"], "title": row["title"], "status": row["status"],
                "evidence": row["next"]}
              for row in rows if done_marker in row["status"]]
    totals = {
        "commits": len(commits),
        "files": len(files),
        "added": sum(item["added"] or 0 for item in files),
        "deleted": sum(item["deleted"] or 0 for item in files),
    }
    status = git(root, "status", "--short").splitlines()
    mapping = test_map(root, [item["path"] for item in files])
    return {
        "schema": 1,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "root": str(root),
        "branch": git(root, "rev-parse", "--abbrev-ref", "HEAD").strip(),
        "head": head,
        "base": base_commit,
        "commits": commits,
        "totals": totals,
        "uncommitted": len([line for line in status if line.strip()]),
        "changed_files": files,
        "closed_backlog": closed,
        "test_map": mapping,
        "evidence_commands": [{"cmd": cmd, "expected": expected}
                               for cmd, expected in EVIDENCE_COMMANDS],
    }


def _short(text, limit):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def render_markdown(data):
    lines = [
        "# Frontier review brief",
        "",
        f"- Сгенерировано: `{data['generated_at']}`",
        f"- Репозиторий: `{data['root']}` (ветка `{data['branch']}`)",
        f"- HEAD: `{data['head']['sha'][:12]}` — {data['head']['subject']} ({data['head']['date']})",
        f"- База сравнения: `{data['base']['sha'][:12]}` — {data['base']['subject']} ({data['base']['date']})",
        f"- Коммитов: {data['totals']['commits']}; изменено файлов: {data['totals']['files']}; "
        f"+{data['totals']['added']} / -{data['totals']['deleted']}; "
        f"неотслеживаемых незакоммиченных строк: {data['uncommitted']}",
        "",
        "## Что уже реализовано (закрытые пункты `wiki\\backlog.md`)",
        "",
        "Не переписывай эти пункты заново. Проверяй их враждебно по доказательствам в тексте и коду.",
        "",
        "| № | Пункт | Статус | Доказательство из бэклога (сокращённо) |",
        "|---:|---|---|---|",
    ]
    for item in data["closed_backlog"]:
        lines.append(f"| {item['n']} | {_short(item['title'], 70)} | {item['status']} | "
                     f"{_short(item['evidence'], 260)} |")
    lines += [
        "",
        "## Коммиты диапазона",
        "",
    ]
    lines += [f"- {entry}" for entry in data["commits"]] or ["- (нет)"]
    lines += [
        "",
        "## Изменённые файлы",
        "",
        "| Файл | + | - |",
        "|---|---:|---:|",
    ]
    for item in data["changed_files"]:
        shown = item["path"]
        if item.get("renamed_from"):
            shown = f"{item['renamed_from']} => {item['path']}"
        lines.append(f"| `{shown}` | {item['added'] if item['added'] is not None else '?'} | "
                     f"{item['deleted'] if item['deleted'] is not None else '?'} |")
    lines += [
        "",
        "## Карта «модуль → тесты» (кто проверяет изменённый код)",
        "",
        "| Модуль | Тестовые модули |",
        "|---|---|",
    ]
    for path, tests in data["test_map"].items():
        lines.append(f"| `{path}` | {', '.join('`' + t + '`' for t in tests) if tests else '—'} |")
    lines += [
        "",
        "## Команды-доказательства (перезапусти сам, не верь этому файлу на слово)",
        "",
    ]
    for entry in data["evidence_commands"]:
        lines.append(f"- `{entry['cmd']}`")
        lines.append(f"  - ожидается: {entry['expected']}")
    lines += [
        "",
        "## Протокол ревью для фронтир-модели",
        "",
        "1. Прочитай этот файл, `skills\\review\\SKILL.md`, `skills\\evidence-first\\SKILL.md` и хвост `state\\journal.md`. Полную историю сессий не читай.",
        "2. Сначала запусти команды-доказательства и сверь их вывод с ожидаемым. Затем выборочно проверяй заявления из таблицы выше по коду и тестам.",
        "3. Не переписывай реализованное. Для каждого подозрительного места сформулируй конкретное утверждение и опровергни или подтверди его командой/тестом.",
        "4. Если меняешь код для проверки гипотезы — сначала зафиксируй исходный результат теста, затем мутируй/проверяй; после проверки верни дерево в исходное состояние.",
        "5. Для найденного дефекта используй `python tools\\affected.py --base <base> --json`, чтобы запускать только затронутые тесты.",
        "6. Формат находки: `файл:строка → проблема → как сломается у владельца → фикс (S/M/L), приоритет P0/P1/P2`. Вердикт: `готово` или `нужны правки (N)`.",
        "7. Бюджет: не более одного решения/приёмки на раунд; Tier 0-1 локально, тяжёлые/платные вызовы моделей не запускать без явного решения владельца.",
        "8. Не удаляй и не переписывай записи журнала/бэклога задним числом; результат ревью добавь новой записью.",
    ]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--base", default=None,
                        help="базовый коммит; по умолчанию — родитель первого коммита за сегодня")
    parser.add_argument("--output", "--out", dest="out", default=None,
                        help="куда записать Markdown (по умолчанию state/audits/frontier-review-brief.md)")
    parser.add_argument("--done-marker", default="25.12",
                        help="подстрока статуса closed-пунктов бэклога (по умолчанию 25.12)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    root = Path(args.root)
    if not root.is_dir():
        print(f"frontier-brief: root not found: {root}", file=sys.stderr)
        return 2
    try:
        data = collect(root, base=args.base, done_marker=args.done_marker)
        if data["base"]["sha"] == data["head"]["sha"]:
            print("frontier-brief: nothing to review (base == HEAD); pass --base", file=sys.stderr)
            return 1
        markdown = render_markdown(data)
        out = Path(args.out) if args.out else root / "state" / "audits" / "frontier-review-brief.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(markdown, encoding="utf-8", newline="\n")
        if args.json:
            print(json.dumps(data, ensure_ascii=False))
        else:
            print(f"frontier-brief: {out}")
            print(f"  base {data['base']['sha'][:12]} -> head {data['head']['sha'][:12]}: "
                  f"{data['totals']['commits']} commits, {data['totals']['files']} files, "
                  f"+{data['totals']['added']}/-{data['totals']['deleted']}, "
                  f"closed backlog rows {len(data['closed_backlog'])}")
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"frontier-brief failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
