"""Local project creation, task routing and review dates. No model or network."""
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys

ROOT = Path(__file__).resolve().parents[1]
RULES = {
    "frontend": r"frontend|фронт|сайт|магазин|плат[её]жная форма|страниц|интерфейс|в[её]рст|лендинг|\bui\b|\bux\b|кнопк|форм[ау]\b",
    "motion": r"motion|анимац|параллакс|parallax|scroll|прокрутк|3d",
    "backend": r"backend|б[эе]к[эе]нд|\bapi\b|сервер|заказ|баз[аеуы] данных|авторизац|плат[её]ж",
    "devops": r"devops|депло|выкат|релиз|deploy|разв[её]рт|откат верс",
    "ai": r"нейросет|промпт|\bllm\b|модел[ьи]|агент|eval|лора|lora",
    "performance": r"simd|оптимиз|производительн|памят|ускор|задержк|latency|тормоз",
}


def plan(task):
    if not task.strip() or len(task) > 2000:
        raise ValueError("expected a short task")
    selected = [k for k, rx in RULES.items() if re.search(rx, task.casefold())]
    checks = ["hachi domain " + k for k in selected]
    if re.search(r"ролик|remotion|моуш[еэ]?н|видеомонтаж|рекламное видео", task.casefold()):
        checks.append("domains/film.md")
    return {"domains": selected, "checks": checks + ["hachi verify"],
            "mode": "suggestions_only", "model_calls": 0}


def check_path(path):
    for p in (path, *path.parents):
        try:
            s = p.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(s.st_mode) or getattr(s, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("links and junctions are not allowed")


def create(name, base, template):
    if (not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", name)
            or re.fullmatch(r"con|aux|nul|prn|com\d|lpt\d", name)):
        raise ValueError("use a short lowercase slug, e.g. my-store")
    if not base.is_absolute() or ".." in base.parts:
        raise ValueError("HACHI_PROJECTS must be an absolute directory")
    return initialize(base / name, template, allow_empty=False)


def initialize(dest, template, allow_empty=True):
    if not dest.is_absolute() or ".." in dest.parts or dest.is_relative_to(template):
        raise ValueError("choose a destination outside the starter")
    check_path(dest)
    if dest.exists() and (not allow_empty or not dest.is_dir() or any(dest.iterdir())):
        raise ValueError("choose a new or empty project folder")
    check_path(template)
    if not (template / "AGENTS.md").is_file():
        raise ValueError("starter unavailable")
    for p in template.rglob("*"):
        check_path(p)
    def exclusive(source, target):
        with open(source, "rb") as src, open(target, "xb") as dst:
            shutil.copyfileobj(src, dst)
        shutil.copymode(source, target)
    shutil.copytree(template, dest, dirs_exist_ok=allow_empty, copy_function=exclusive)
    return dest


def audit(today):
    rows = json.loads((ROOT / "domains/review.json").read_text(encoding="utf-8"))
    if set(rows) != set(RULES):
        raise ValueError("missing review date or card")
    stale = []
    for key, row in rows.items():
        age = (today - dt.date.fromisoformat(row["reviewed"])).days
        if age < 0 or age >= row["days"] or not (ROOT / "domains" / (key + ".md")).is_file():
            stale.append(key)
    return {"as_of": today.isoformat(), "due": stale, "checked_online": False}


def main(args):
    match args:
        case ["init", dest]:
            print(initialize(Path(dest), ROOT / "templates/starter"))
        case ["new", name]:
            base = Path(os.environ.get("HACHI_PROJECTS", ROOT / "projects"))
            print(create(name, base, ROOT / "templates/starter"))
        case ["plan", task]:
            print(json.dumps(plan(task)))
        case ["freshness"]:
            report = audit(dt.date.today())
            print(json.dumps(report))
            return 1 if report["due"] else 0
        case _:
            raise ValueError("new <slug> | plan <task> | freshness")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (ValueError, OSError) as exc:
        sys.exit(str(exc))
