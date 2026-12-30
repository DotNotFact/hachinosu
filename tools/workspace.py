"""Local project creation, task routing and review dates. No model or network."""
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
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


def normalize_task(s):
    return ' '.join(s.casefold().split())


def plan(task):
    if not task.strip() or len(task) > 2000:
        raise ValueError("expected a short task")
    normalized = normalize_task(task)
    selected = [k for k, rx in RULES.items() if re.search(rx, normalized)]
    checks = ["hachi domain " + k for k in selected]
    if re.search(r"ролик|remotion|моуш[еэ]?н|видеомонтаж|рекламное видео", normalized):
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


CORE = {"grill-me", "grill-with-docs", "diagnosing-bugs", "review", "verification-before-completion"}
STARTER = """.devcontainer/devcontainer.json .githooks/pre-commit
.gitignore AGENTS.md docs/.gitkeep hooks/verify.ps1 inbox/.gitkeep rules/.gitkeep
skills/.gitkeep state/journal.md tests/test_starter.py""".split()


# Confirmed risks from the interview. Free text in plan() stays advisory.
RISKS = {
    "frontend": ("frontend-design", "web-design-guidelines webapp-testing uix-consistency",
                 "domains/frontend.md agents/ui-reviewer.md rules/uix-consistency.md rules/visual-loop.md"),
    "backend": ("domain-modeling", "schema security-audit", "domains/backend.md agents/architect.md"),
    "cli": ("test-authoring", "diagnosing-bugs", "rules/bash.md agents/test-runner.md"),
    "film": ("motion-craft-lite", "proof-of-work", "domains/film.md agents/motion-critic.md rules/visual-loop.md"),
    "motion": ("motion-craft-lite", "webapp-testing", "domains/motion.md rules/visual-loop.md"),
    "ai": ("eval-runner", "prompt-hygiene", "domains/ai.md agents/eval-critic.md"),
    "devops": ("security-sandbox", "using-git-worktrees", "domains/devops.md rules/approvals.md"),
    "performance": ("test-authoring", "diagnosing-bugs", "domains/performance.md agents/perf-reviewer.md"),
    "security": ("security-sandbox", "security-audit", "rules/approvals.md agents/auditor.md"),
    "rust": ("rust-best-practices", "rust-testing", "agents/code-reviewer.md"),
}


def selection(spec):
    if not isinstance(spec, dict) or set(spec) - {"risks", "include", "exclude"}:
        raise ValueError("expected risks, include and exclude only")
    for values in spec.values():
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            raise ValueError("use arrays of names")
    risks = set(spec.get("risks", []))
    include, exclude = (set(spec.get(k, [])) for k in ("include", "exclude"))
    if not risks or risks - RISKS.keys():
        raise ValueError(f"uncovered risks {sorted(risks - RISKS.keys())}, choose from {sorted(RISKS)}")
    index = ROOT / "templates/skill-pack.json"
    check_path(index)
    pinned = json.loads(index.read_text(encoding="utf-8"))
    available = {p.split("/")[1] for p in pinned if p.startswith("skills/") and p.endswith("/SKILL.md")}
    reasons = {"verification-before-completion": ["verification"]}
    required = set(reasons) | include
    resources = {"rules/verification.md"}
    for risk in sorted(risks):
        primary, optional, paths = RISKS[risk]
        required.add(primary)
        resources.update(paths.split())
        for skill in [primary, *optional.split()]:
            reasons.setdefault(skill, []).append(risk)
    for skill in include:
        reasons.setdefault(skill, []).append("include")
    for skill, dependency in (("proof-of-work", "claims-check"), ("claims-check", "evidence-first")):
        if skill in reasons and skill not in exclude:
            required.add(dependency)
            reasons.setdefault(dependency, []).append(skill)
    unknown = (reasons.keys() | exclude) - available
    if unknown or resources - pinned.keys():
        raise ValueError(f"missing pack entries: {sorted(unknown | (resources - pinned.keys()))}")
    if required & exclude:
        raise ValueError(f"cannot exclude required skills: {sorted(required & exclude)}")
    skills = sorted(reasons.keys() - exclude)
    return {"profile": "auto", "skills": skills, "resources": sorted(resources),
            "reasons": {s: reasons[s] for s in skills}, "excluded": sorted(exclude),
            "risks": sorted(risks), "starter": STARTER}


def parse_profile(args):
    if not args:
        return "core"
    if len(args) == 1 and args[0] in ("core", "full", "minimal"):
        return args[0]
    if len(args) == 2 and args[0] == "auto":
        path = Path(args[1]).absolute()
        check_path(path)
        if not path.is_file() or path.stat().st_size > 65536:
            raise ValueError("expected a local risk list up to 64 KiB")
        return selection(json.loads(path.read_text(encoding="utf-8-sig")))
    raise ValueError("choose core, full, minimal or auto <risks.json>")


def project_pack(profile):
    selected = profile if isinstance(profile, dict) else None
    if selected is not None:
        profile = "auto"
    if profile == "minimal":
        return {}
    if selected is None and profile not in ("core", "full"):
        raise ValueError("choose core, full or minimal")
    wanted = set(selected["skills"]) if selected else CORE
    resources = set(selected["resources"]) if selected else {"rules/verification.md"}
    index = ROOT / "templates/skill-pack.json"
    check_path(index)
    pinned = json.loads(index.read_text(encoding="utf-8"))
    # The authoring checkout has private source files. Use the same redaction
    # as the public distribution, and validate both variants against one list.
    exporter = ROOT / "scripts/export-kit.py"
    clean = runpy.run_path(str(exporter))["inputs"]() if exporter.exists() else None
    files = {}
    for path, digest in pinned.items():
        parts = path.split("/")
        if any(not item or item in (".", "..") or "\\" in item or ":" in item for item in parts):
            raise ValueError("unsafe skill pack path")
        if profile != "full" and path not in {"VERSION", "LICENSE", "THIRD_PARTY.md"} | resources:
            if len(parts) < 3 or parts[0] != "skills" or parts[1] not in wanted:
                continue
        if clean is None:
            source = ROOT / path
            check_path(source)
            data = source.read_text(encoding="utf-8-sig").encode("utf-8")
        else:
            data = clean[path]
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"unreviewed pack file: {path}")
        target = (".agents/" if parts[0] == "skills" else ".hachi/") + path
        files[target] = data
    names = {path.split("/")[2] for path in files if path.endswith("/SKILL.md")}
    if not wanted <= names or any(f".agents/skills/{s}/evals.md" not in files for s in names):
        raise ValueError("incomplete skill pack")
    lock = {"profile": profile, "version": files[".hachi/VERSION"].decode().strip(),
            "skills": sorted(names), "files": {p: hashlib.sha256(b).hexdigest() for p,b in files.items()}}
    if selected:
        lock["selection"] = selected
    files[".hachi/lock.json"] = (json.dumps(lock, ensure_ascii=False, indent=2)+"\n").encode()
    files["CLAUDE.md"] = b"Read AGENTS.md first. Load relevant skills from .agents/skills/ on demand.\n"
    return files


def create(name, base, template, profile="core"):
    if (not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", name)
            or re.fullmatch(r"con|aux|nul|prn|com\d|lpt\d", name)):
        raise ValueError("use a short lowercase slug, e.g. my-store")
    if not base.is_absolute() or ".." in base.parts:
        raise ValueError("HACHI_PROJECTS must be an absolute directory")
    return initialize(base / name, template, allow_empty=False, profile=profile)


def initialize(dest, template, allow_empty=True, profile="core"):
    if not dest.is_absolute() or ".." in dest.parts or dest.is_relative_to(template):
        raise ValueError("choose a destination outside the starter")
    check_path(dest)
    if dest.exists() and (not allow_empty or not dest.is_dir() or any(dest.iterdir())):
        raise ValueError("choose a new or empty project folder")
    check_path(template)
    for rel in STARTER:
        check_path(template / rel)
        if not (template / rel).is_file():
            raise ValueError(f"starter unavailable: {rel}")
    pack = project_pack(profile)
    dest.mkdir(parents=True, exist_ok=allow_empty)
    for rel in STARTER:
        source, target = template / rel, dest / rel
        check_path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(source, "rb") as src, open(target, "xb") as dst:
            shutil.copyfileobj(src, dst)
            if rel == "AGENTS.md" and pack:
                label = "auto" if isinstance(profile, dict) else profile
                dst.write(f"\nHachinosu profile: {label} (.hachi/lock.json)\n".encode())
        shutil.copymode(source, target)
    for rel, data in pack.items():
        file = dest / rel
        check_path(file)
        file.parent.mkdir(parents=True, exist_ok=True)
        with file.open("xb") as stream:
            stream.write(data)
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
        case ["update", dest, spec, *confirm] | ["rollback", dest, spec, *confirm]:
            update = runpy.run_path(str(ROOT / "tools/pack_update.py"))["run"]
            result = update(Path(dest).absolute(), args[0], spec, confirm, check_path, parse_profile, project_pack)
            print(json.dumps(result, indent=2, ensure_ascii=False))
        case ["pack"] | ["new", _, "auto"] | ["init", _, "auto"]:
            print(json.dumps({
                "status": "needs_interview", "skill": "grill-me",
                "question": "Что должен уметь пользователь в готовом проекте?",
                "risks": sorted(RISKS),
                "next": "После интервью запишите подтверждённые риски в risks.json и выполните hachi pack risks.json",
                "example": {"risks": ["cli"]},
            }, ensure_ascii=False, indent=2))
            return 0 if args == ["pack"] else 2
        case ["pack", path]:
            print(json.dumps(parse_profile(["auto", path]), indent=2))
        case ["init", dest, *profile]:
            print(initialize(Path(dest), ROOT / "templates/starter", profile=parse_profile(profile)))
        case ["new", name, *profile]:
            base = Path(os.environ.get("HACHI_PROJECTS", ROOT / "projects"))
            print(create(name, base, ROOT / "templates/starter", parse_profile(profile)))
        case ["plan", task]:
            print(json.dumps(plan(task)))
        case ["freshness"]:
            report = audit(dt.date.today())
            print(json.dumps(report))
            return 1 if report["due"] else 0
        case _:
            raise ValueError("new <slug> | init <dir> | pack <risks.json> | update <dir> <risks.json> [apply TOKEN] | rollback <dir> ID | plan <task> | freshness")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (ValueError, OSError) as exc:
        sys.exit(str(exc))
