"""eval-run.py - прогон eval-кейсов скилла в отдельной рабочей папке.

Временная папка не ограничивает права процесса. Запускайте только доверенный ввод.

По умолчанию dry-run: показывает план. `--run` исполняет кейсы через
`opencode run`, пишет след в state\\traces, запись результата в
evals\\coding-agent\\results и строку в STATS.md. `--judge` добавляет
оценку по рубрике вторым прогоном (модель-судья, не источник истины).

В trace и JSON записи добавляется `wilson_interval` (Wilson score interval
по фактическим passes/attempts; null при нулевых/неизвестных попытках).
Итоговая строка `eval_stats: {...}` содержит attempts/passes и Wilson.

Holdout:
  --holdout-file PATH      id holdout-кейсов (JSONL с полем id или текст);
                            обычный прогон их исключает и не показывает модели;
  --exclude-ids-file PATH  дополнительные id для исключения;
  --holdout-only           запускать только holdout-кейсы (без --holdout-file
                            берётся evals\\golden\\holdout.jsonl).
Без этих флагов поведение прежнее.

Использование:
    python tools\\eval-run.py handoff
    python tools\\eval-run.py handoff --run --model opencode/subq-savant-1.4-free
    python tools\\eval-run.py handoff --run --model provider/model --judge opencode/qwen3.5-plus --max-cases 1
    python tools\\eval-run.py handoff --holdout-file evals\\golden\\holdout.jsonl
    python tools\\eval-run.py handoff --holdout-only --holdout-file evals\\golden\\holdout.jsonl
"""

import argparse
import hashlib
import math
import uuid
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

_TOOLS = str(Path(__file__).resolve().parent)
if _TOOLS not in sys.path:
    sys.path.insert(0, _TOOLS)

import event_log
import harness_tag

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "skills"
RESULTS = ROOT / "evals" / "coding-agent" / "results"
STATS = ROOT / "evals" / "coding-agent" / "STATS.md"
TRACES = ROOT / "state" / "traces"

CASE_RE = re.compile(r"^###\s+Кейс\s+(\d+)\s*:\s*(.+)$")
SKILL_LOADED_RE = re.compile(r"^(?:\.agents/skills|skills)/([\w-]+)/SKILL\.md$")


def parse_cases(text):
    cases, cur, mode = [], None, None
    for line in text.splitlines():
        m = CASE_RE.match(line.strip())
        if m:
            if cur:
                cases.append(cur)
            cur = {"n": int(m.group(1)), "title": m.group(2).strip(), "prompt": [], "expected": [], "fail": []}
            mode = None
            continue
        if cur is None:
            continue
        stripped = line.strip()
        low = stripped.lower()
        if low.startswith("**prompt"):
            mode = "prompt"
            cur["prompt"].append(stripped.split(":", 1)[-1].strip().lstrip("*").strip())
        elif low.startswith("**expected"):
            mode = "expected"
        elif low.startswith("**fail"):
            mode = "fail"
            inline = stripped.partition(":")[2].strip().lstrip("*").strip()
            if inline:
                cur["fail"].append(inline)
        elif stripped.startswith("## "):
            cases.append(cur)
            cur, mode = None, None
        elif mode == "prompt" and stripped:
            cur["prompt"].append(stripped)
        elif mode == "expected" and stripped.startswith("- [ ]"):
            cur["expected"].append(stripped[5:].strip())
        elif mode == "fail" and stripped.startswith("- "):
            cur["fail"].append(stripped[2:].strip())
    if cur:
        cases.append(cur)
    for case in cases:
        case["prompt"] = " ".join(case["prompt"]).strip()
    return cases


def measured_usage(raw):
    """Only explicit provider counters, never numbers in model text."""
    steps = {}
    summary = None
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "step_finish":
            part = event.get("part")
            if not isinstance(part, dict) or not isinstance(part.get("tokens"), dict):
                return None
            t = part["tokens"]
            pair = t.get("input"), t.get("output")
            if not all(type(v) is int and v >= 0 for v in pair):
                return None
            key = part.get("id")
            if not isinstance(key, str) or not key:
                key = len(steps)
            if key in steps and steps[key] != pair:
                return None
            steps[key] = pair
        elif isinstance(event.get("usage"), dict):
            t = event["usage"]
            pair = t.get("input_tokens", t.get("prompt_tokens")), t.get("output_tokens", t.get("completion_tokens"))
            if all(type(v) is int and v >= 0 for v in pair):
                summary = pair
    return tuple(map(sum, zip(*steps.values()))) if steps else summary


def _cache_pair(tokens):
    if not isinstance(tokens, dict):
        return None
    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
    read = cache.get("read", tokens.get("cache_read_input_tokens", tokens.get("cache_read_tokens")))
    write = cache.get("write", tokens.get("cache_creation_input_tokens", tokens.get("cache_write_tokens")))
    for detail_key in ("prompt_tokens_details", "input_tokens_details"):
        details = tokens.get(detail_key)
        if isinstance(details, dict) and read is None:
            read = details.get("cached_tokens")
    found = False
    if type(read) is int and read >= 0:
        found = True
    else:
        read = 0
    if type(write) is int and write >= 0:
        found = True
    else:
        write = 0
    return (read, write) if found else None


def measured_cache(raw):
    """Return (cache_read_tokens, cache_write_tokens) from explicit provider counters only."""
    steps = {}
    summary = None
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "step_finish":
            part = event.get("part")
            pair = _cache_pair(part.get("tokens")) if isinstance(part, dict) else None
            if pair is not None:
                key = part.get("id")
                if not isinstance(key, str) or not key:
                    key = len(steps)
                steps[key] = pair
        elif isinstance(event.get("usage"), dict):
            pair = _cache_pair(event["usage"])
            if pair is not None:
                summary = pair
    if steps:
        return tuple(map(sum, zip(*steps.values())))
    return summary


def _nonnegative_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0:
        return None
    return value


def _event_cost(payload):
    if not isinstance(payload, dict):
        return None
    for key in ("cost", "usd", "total_cost"):
        if key in payload:
            return _nonnegative_number(payload[key])
    return None


def _measured_cost_state(raw):
    """Return (explicit_total_or_None, saw_any_explicit_cost)."""
    steps = {}
    missing = False
    summary = None
    saw_cost = False
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "step_finish":
            part = event.get("part")
            if not isinstance(part, dict):
                missing = True
                continue
            cost = _event_cost(part)
            if cost is None:
                missing = True
                continue
            saw_cost = True
            key = part.get("id")
            if not isinstance(key, str) or not key:
                key = len(steps)
            if key in steps and steps[key] != cost:
                return None, True
            steps[key] = cost
        else:
            cost = _event_cost(event)
            if cost is None and isinstance(event.get("usage"), dict):
                cost = _event_cost(event["usage"])
            if cost is not None:
                saw_cost = True
                summary = cost
    if missing:
        return None, saw_cost
    if steps:
        return sum(steps.values()), True
    return summary, saw_cost


def measured_cost(raw):
    """Return explicit provider cost in usd from usage events only, else None."""
    return _measured_cost_state(raw)[0]


def _registry_models(registry_path=None):
    path = Path(registry_path) if registry_path is not None else ROOT / "state" / "models" / "registry.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set(), set()
    if not isinstance(data, dict):
        return set(), set()
    free = set()
    if isinstance(data.get("openrouter_free"), list):
        free = {item for item in data["openrouter_free"] if isinstance(item, str) and item}
    basalt = set()
    if isinstance(data.get("basalt"), list):
        for row in data["basalt"]:
            if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"]:
                basalt.add(row["id"])
    return free, basalt


def confirmed_zero_price(model, registry_path=None):
    """True only for a model with a confirmed zero price: explicit :free/-free id,
    local basalt model, or an id from the free-only registry snapshot."""
    if not isinstance(model, str) or not model.strip():
        return False
    model = model.strip()
    free, basalt = _registry_models(registry_path)
    parts = model.split("/")
    variants = {"/".join(parts[index:]) for index in range(len(parts))}
    if variants & free:
        return True
    lower = model.lower()
    if lower.endswith(":free") or lower.endswith("-free"):
        return True
    if lower.startswith("basalt/"):
        return True
    if variants & basalt:
        return True
    return False


def measured_usd(raw, model=None, registry_path=None):
    """Explicit provider cost, else 0.0 only for a confirmed zero-price model, else None."""
    cost, saw_cost = _measured_cost_state(raw)
    if cost is not None:
        return cost
    if saw_cost:
        return None
    if confirmed_zero_price(model, registry_path):
        return 0.0
    return None


def _summary_cache_detail(usage):
    if not isinstance(usage, dict):
        return None
    input_value = usage.get("input_tokens", usage.get("prompt_tokens"))
    cache = usage.get("cache")
    if isinstance(cache, dict) and ("read" in cache or "write" in cache):
        read, write = cache.get("read", 0), cache.get("write", 0)
        if type(input_value) is not int or input_value < 0:
            return None
        if type(read) is not int or read < 0 or type(write) is not int or write < 0:
            return None
        return (read, write, input_value + read + write)
    if any(key in usage for key in ("cache_read_input_tokens", "cache_creation_input_tokens",
                                     "cache_read_tokens", "cache_write_tokens")):
        read = usage.get("cache_read_input_tokens", usage.get("cache_read_tokens", 0))
        write = usage.get("cache_creation_input_tokens", usage.get("cache_write_tokens", 0))
        if type(input_value) is not int or input_value < 0:
            return None
        if type(read) is not int or read < 0 or type(write) is not int or write < 0:
            return None
        return (read, write, input_value + read + write)
    for detail_key in ("prompt_tokens_details", "input_tokens_details"):
        details = usage.get(detail_key)
        if isinstance(details, dict) and "cached_tokens" in details:
            cached = details.get("cached_tokens")
            if type(input_value) is not int or input_value < 0:
                return None
            if type(cached) is not int or cached < 0:
                return None
            return (cached, 0, input_value)
    return None


def measured_cache_detail(raw):
    """Return (cache_read, cache_write, input_total) from explicit counters or None.
    input_total is the full prompt denominator: non-cached input + cache read + cache write
    for OpenCode step_finish, prompt_tokens for OpenAI-style cached_tokens details."""
    steps = {}
    summary = None
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "step_finish":
            part = event.get("part")
            if not isinstance(part, dict) or not isinstance(part.get("tokens"), dict):
                return None
            tokens = part["tokens"]
            pair = _cache_pair(tokens)
            input_value = tokens.get("input")
            if pair is None or type(input_value) is not int or input_value < 0:
                return None
            key = part.get("id")
            if not isinstance(key, str) or not key:
                key = len(steps)
            row = (pair[0], pair[1], input_value + pair[0] + pair[1])
            if key in steps and steps[key] != row:
                return None
            steps[key] = row
        elif isinstance(event.get("usage"), dict):
            row = _summary_cache_detail(event["usage"])
            if row is not None:
                summary = row
    if steps:
        return (sum(row[0] for row in steps.values()),
                sum(row[1] for row in steps.values()),
                sum(row[2] for row in steps.values()))
    return summary


def _cache_ratio(detail):
    if detail is None:
        return None
    read, write, total = detail
    if total <= 0:
        return None
    return round(read / total, 6)


def measured_cache_ratio(raw):
    """Return cache hit ratio 0..1 from explicit counters, else None."""
    return _cache_ratio(measured_cache_detail(raw))


def _format_usd(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "unknown"
    return f"{value:.10g}"


def format_resources(tokens=None, cache=None, usd=None, elapsed_ms=None):
    """Format the per-turn resource counter: tokens=… cache=… usd=… elapsed_ms=…"""
    tokens_text = (f"{tokens[0]}/{tokens[1]}"
                    if isinstance(tokens, (tuple, list)) and len(tokens) == 2 else "unknown")
    cache_text = (f"{cache[0]}/{cache[1]}"
                   if isinstance(cache, (tuple, list)) and len(cache) == 2 else "unknown")
    usd_text = "unknown" if usd is None else _format_usd(usd)
    elapsed_text = (str(int(elapsed_ms))
                     if isinstance(elapsed_ms, (int, float)) and not isinstance(elapsed_ms, bool)
                     else "unknown")
    return f"tokens={tokens_text} cache={cache_text} usd={usd_text} elapsed_ms={elapsed_text}"


def trace_record(skill, case, model, tokens_in, tokens_out, gate, outcome, files_loaded=None,
                  cache=None, cache_hit_ratio=None, usd=None, skill_hashes=None, wilson=None):
    # files_loaded — факт: что лежало в песочнице. skills_loaded НЕ пишем:
    # наличие SKILL.md не доказывает, что модель его прочитала.
    rec = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "session": "eval-run",
        "task": f"{skill}#{case['n']}",
        "round": case["n"],
        "model": model,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "gate": gate,
        "outcome": outcome,
    }
    if files_loaded:
        rec["files_loaded"] = files_loaded
    if cache is not None:
        rec["cache_read_tokens"] = cache[0]
        rec["cache_write_tokens"] = cache[1]
    if cache_hit_ratio is not None:
        rec["cache_hit_ratio"] = cache_hit_ratio
    if usd is not None:
        rec["usd"] = usd
    if skill_hashes is not None:
        rec["skill_hashes"] = skill_hashes
    if wilson is not None:
        rec["wilson_interval"] = wilson
    return rec


def run_end_event(run_id, skill, trace, skill_hashes=None, error=None):
    """Build a validated-by-event_log run_end event from a trace record."""
    status = "ok" if trace["outcome"] == "done" else (
        "error" if trace["outcome"] == "blocked" else "fail")
    event = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "event": "run_end",
        "run_id": run_id,
        "status": status,
        "model": trace["model"],
        "tokens_in": trace["tokens_in"],
        "tokens_out": trace["tokens_out"],
        "usd": trace.get("usd"),
        "skill": skill,
    }
    for field in ("cache_read_tokens", "cache_write_tokens", "elapsed_ms"):
        if field in trace and trace[field] is not None:
            target = "latency_ms" if field == "elapsed_ms" else field
            event[target] = trace[field]
    if skill_hashes:
        key = f"skills/{skill}/SKILL.md"
        if key in skill_hashes:
            event["skill_sha256"] = skill_hashes[key]
    if error:
        event["error"] = error
    return event


def render_plan(skill, cases, model, judge, run, timeout):
    lines = [
        f"skill: {skill}",
        f"кейсов: {len(cases)}",
        f"модель: {model}" + (f" · судья: {judge}" if judge else ""),
        f"таймаут кейса: {timeout}s · режим: {'RUN' if run else 'dry-run'}",
    ]
    for case in cases:
        lines.append(f"  [{case['n']}] {case['title']} (expected {len(case['expected'])}, fail {len(case['fail'])})")
    if not run:
        lines.append("Dry-run: добавь --run --model <модель>, чтобы исполнять (тратит токены).")
    return "\n".join(lines)


def _linked(p):
    """True if p or any parent is a symlink/junction (reparse point).
    Unlike resolve()==path, tolerates Windows 8.3 short names (DOTNOT~1)."""
    for q in (p, *p.parents):
        try:
            st = os.lstat(q)
        except OSError:
            continue
        if os.path.islink(q) or (getattr(st, "st_file_attributes", 0) & 0x400):
            return True
    return False


def plain_file(path):
    return path.is_file() and not _linked(path)


def skill_hash_report(files_loaded, skills_root=None):
    """Return (hashes, missing) for SKILL.md files actually listed in files_loaded.

    Keys are 'skills/<name>/SKILL.md'; values are SHA-256 of the file bytes.
    A missing file is skipped and reported in missing - never given a fake hash.
    """
    root = Path(skills_root) if skills_root is not None else SKILLS
    hashes = {}
    missing = []
    for entry in files_loaded or []:
        if not isinstance(entry, str):
            continue
        match = SKILL_LOADED_RE.match(entry.replace("\\", "/"))
        if not match:
            continue
        name = match.group(1)
        key = f"skills/{name}/SKILL.md"
        path = root / name / "SKILL.md"
        if not plain_file(path):
            missing.append(key)
            continue
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            missing.append(key)
            continue
        hashes[key] = digest
    return hashes, missing


def skill_hashes(files_loaded, skills_root=None):
    """Return {'skills/<name>/SKILL.md': '<sha256>'} for loaded skills on disk."""
    return skill_hash_report(files_loaded, skills_root)[0]


def input_digest(sandbox, case, timeout):
    files = [(f.relative_to(sandbox).as_posix(), hashlib.sha256(f.read_bytes()).hexdigest())
             for f in sorted(sandbox.rglob("*")) if f.is_file()]
    payload = json.dumps([case, timeout, files], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def make_sandbox(skill):
    if not re.fullmatch(r"[\w-]+", skill):
        raise ValueError("invalid skill name")
    files = [(SKILLS / skill / "SKILL.md", Path(".agents") / "skills" / skill / "SKILL.md")]
    if skill == "claims-check":
        files.append((ROOT / "tools" / "claims-check.py", Path("tools/claims-check.py")))
    if not all(plain_file(src) for src, _ in files):
        raise ValueError("linked input not allowed")
    sandbox = Path(tempfile.mkdtemp(prefix="pw-eval-"))
    try:
        for src, rel in files:
            dest = sandbox / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
    except OSError:
        shutil.rmtree(sandbox)
        raise
    return sandbox, [rel.as_posix() for _, rel in files]


def opencode_cmd(*args):
    exe = shutil.which("opencode")
    if not exe:
        return None
    if exe.lower().endswith((".cmd", ".bat")):
        return ["cmd", "/c", exe, *args]  # approval-scan: allow cmd-shell - Windows .cmd shim
    return [exe, *args]


def run_opencode(prompt, model, cwd, timeout):
    started = time.monotonic()
    cmd = opencode_cmd("run", "-m", model, "--format", "json")
    if not cmd:
        return "", "opencode не найден в PATH", -2, 0.0, False
    try:
        proc = subprocess.run(
            cmd, cwd=cwd, input=prompt, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout
        )
        return proc.stdout, proc.stderr, proc.returncode, round(time.monotonic() - started, 1), False
    except subprocess.TimeoutExpired as exc:
        return (exc.stdout or "") if isinstance(exc.stdout, str) else "", "timeout", -1, timeout, True


def judge_prompt(case, output):
    expected = "\n".join(f"- {x}" for x in case["expected"]) or "- (нет чек-листа)"
    fails = "\n".join(f"- {x}" for x in case["fail"]) or "- (не заданы)"
    return (
        "Ты - строгий грейдер eval-кейса. Твой ответ - РОВНО одна строка JSON без markdown, "
        "без текста до или после. Шаблон: "
        '{"items":[{"item":"<пункт чек-листа>","pass":true}],"verdict":"pass","reason":""} '
        "или verdict \"fail\" с обязательным reason (строка до 500 символов: что именно не так).\n\n"
        f"## Чек-лист правильного ответа\n{expected}\n\n"
        f"## Признаки провала\n{fails}\n\n"
        f"## Ответ проверяемого агента (может быть обрезан)\n```\n{output[:6000]}\n```"
    )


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


def _json_objects(raw):
    for match in re.finditer(r"\{", raw):
        depth = 0
        for i in range(match.start(), len(raw)):
            if raw[i] == "{":
                depth += 1
            elif raw[i] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        yield json.loads(raw[match.start(): i + 1])
                    except json.JSONDecodeError:
                        break
                    break


def parse_judge(raw):
    verdicts = [obj for obj in _json_objects(raw) if isinstance(obj, dict) and "verdict" in obj]
    return verdicts[-1] if verdicts else None


def valid_judge(candidate, expected):
    if not isinstance(candidate, dict) or candidate.get("verdict") not in ("pass", "fail"):
        return False
    items = candidate.get("items")
    if not (isinstance(items, list) and len(items) == len(expected)
            and all(isinstance(item, dict) and type(item.get("pass")) is bool
                    and item.get("item") == item_expected
                    for item, item_expected in zip(items, expected))):
        return False
    if candidate["verdict"] == "fail":
        reason = candidate.get("reason")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
            return False
    elif not all(item["pass"] for item in items):
        return False
    return True


def accepted_case_count(cases, passes, min_passes, repeat):
    needed = min_passes if min_passes else repeat
    return sum(1 for case in cases if passes.get(case["n"], 0) >= needed)


def wilson_interval(successes, trials, z=1.96):
    """Wilson score interval for a binomial proportion (stdlib only).

    Returns (low, high) rounded to 6 decimals and clipped to [0, 1].
    Returns None when trials <= 0, counts are invalid, or z <= 0.
    """
    if isinstance(successes, bool) or isinstance(trials, bool):
        return None
    if not isinstance(successes, int) or not isinstance(trials, int):
        return None
    if trials <= 0 or successes < 0 or successes > trials:
        return None
    if isinstance(z, bool) or not isinstance(z, (int, float)) or z <= 0:
        return None
    p = successes / trials
    z_value = float(z)
    z2 = z_value * z_value
    denominator = 1.0 + z2 / trials
    center = (p + z2 / (2.0 * trials)) / denominator
    margin = z_value * math.sqrt((p * (1.0 - p) + z2 / (4.0 * trials)) / trials) / denominator
    low = max(0.0, min(1.0, center - margin))
    high = max(0.0, min(1.0, center + margin))
    return (round(low, 6), round(high, 6))


def wilson_result(successes, trials, z=1.96):
    """JSON-friendly Wilson interval with the counts it was computed from."""
    interval = wilson_interval(successes, trials, z)
    if interval is None:
        return None
    return {
        "low": interval[0],
        "high": interval[1],
        "successes": successes,
        "trials": trials,
        "z": z,
    }


def read_case_ids(path):
    """Read case ids from JSONL rows with string 'id' or plain text lists.

    Plain text lines may contain ids separated by commas or whitespace.
    """
    ids = set()
    for lineno, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("{"):
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise ValueError(f"{path}:{lineno}: invalid JSON: {exc}") from exc
            if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
                raise ValueError(f"{path}:{lineno}: missing string id")
            ids.add(row["id"])
            continue
        for token in re.split(r"[,\s]+", line):
            if token:
                ids.add(token)
    return ids


def select_cases(cases, skill, holdout_ids=None, exclude_ids=None, holdout_only=False):
    """Filter cases by skill#N ids without exposing holdout cases to tuning runs."""
    if holdout_only and holdout_ids is None:
        raise ValueError("--holdout-only requires holdout ids (--holdout-file)")
    holdout = set(holdout_ids) if holdout_ids is not None else None
    excluded = set(exclude_ids) if exclude_ids is not None else set()
    selected = []
    for case in cases:
        case_id = f"{skill}#{case['n']}"
        if holdout_only:
            keep = case_id in holdout and case_id not in excluded
        else:
            keep = case_id not in excluded and (holdout is None or case_id not in holdout)
        if keep:
            selected.append(case)
    return selected


def stats_row(skill, case, model, run_id, passed, tokens_in, tokens_out, seconds, rel_file, judge):
    note = "exec ok" if passed else "exec failed"
    note += f", rubric {judge.get('verdict')}" if judge else ", ungraded"
    return (
        f"| {datetime.now().strftime('%d.%m.%Y')} | {model} | eval-run | {skill}#{case['n']} | {run_id} | "
        f"— | {tokens_in} | {tokens_out} | {seconds:.0f} | {rel_file} | {note} |"
    )


def append_stats(row):
    STATS.parent.mkdir(parents=True, exist_ok=True)
    if not STATS.exists():
        STATS.write_text(
            "# STATS: прогоны evals (append-only)\n\n"
            "| Дата | Модель | Харнес | Задача | Run | Pass | Tokens in | Tokens out | Wall, с | Файл прогона | Заметки |\n"
            "|---|---|---|---|---|---|---|---|---|---|---|\n",
            encoding="utf-8",
        )
    with STATS.open("a", encoding="utf-8") as fh:
        fh.write(row + "\n")


def run_identity(root):
    """Snapshot once per batch. A standalone export may have no Git checkout."""
    identity = {}
    try:
        version = (root / "VERSION").read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError):
        version = ""
    if harness_tag.SEMVER.fullmatch(version) and version.isascii():
        identity["harness_version"] = version
    if (root / ".git").exists():
        try:
            head = harness_tag.git(root, "rev-parse", "--verify", "HEAD^{commit}")
            if not head.returncode and re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", head.stdout.strip()):
                identity["commit"] = head.stdout.strip()
        except OSError:
            return identity
    return identity


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("skill")
    ap.add_argument("--model")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--min-passes", type=int, default=0,
                    help="сколько из --repeat попыток должно пройти (0 = все)")
    ap.add_argument("--judge", default=None)
    ap.add_argument("--max-cases", type=int, default=3)
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--event-log", default=None,
                    help="путь к JSONL журналу событий; по умолчанию не пишется")
    ap.add_argument("--holdout-file", default=None,
                    help="JSONL/txt с id holdout-кейсов (skill#N); обычный прогон их исключает")
    ap.add_argument("--exclude-ids-file", default=None,
                    help="JSONL/txt с id, которые исключить из этого прогона")
    ap.add_argument("--holdout-only", action="store_true",
                    help="запускать только holdout-кейсы (по умолчанию evals/golden/holdout.jsonl)")
    args = ap.parse_args(argv[1:])

    if args.run and not args.model:
        print("--run requires an explicit --model")
        return 2
    if (not re.fullmatch(r"[\w-]+", args.skill)
            or any(value is not None and not re.fullmatch(r"[\w][\w./:+-]*", value)
                   for value in (args.model, args.judge))
            or min(args.timeout, args.repeat, args.max_cases) < 1
            or args.min_passes < 0 or args.min_passes > args.repeat):
        print("invalid skill, model or limits")
        return 2
    evals = SKILLS / args.skill / "evals.md"
    if not evals.exists() or not plain_file(evals):
        print("evals.md missing or linked")
        return 2

    holdout_path = args.holdout_file
    if holdout_path is None and args.holdout_only:
        holdout_path = ROOT / "evals" / "golden" / "holdout.jsonl"
    holdout_ids = None
    exclude_ids = set()
    try:
        if holdout_path is not None:
            holdout_file = Path(holdout_path)
            if not holdout_file.is_absolute():
                holdout_file = ROOT / holdout_file
            if not plain_file(holdout_file):
                print(f"holdout file missing or linked: {holdout_file}")
                return 2
            holdout_ids = read_case_ids(holdout_file)
        if args.exclude_ids_file is not None:
            exclude_file = Path(args.exclude_ids_file)
            if not exclude_file.is_absolute():
                exclude_file = ROOT / exclude_file
            if not plain_file(exclude_file):
                print(f"exclude ids file missing or linked: {exclude_file}")
                return 2
            exclude_ids = read_case_ids(exclude_file)
    except (OSError, ValueError) as exc:
        print(f"cannot read id file: {exc}")
        return 2

    all_cases = parse_cases(evals.read_text(encoding="utf-8", errors="replace"))
    cases = select_cases(
        all_cases, args.skill, holdout_ids=holdout_ids,
        exclude_ids=exclude_ids, holdout_only=args.holdout_only,
    )[: args.max_cases]
    if not cases:
        if holdout_ids is not None or exclude_ids or args.holdout_only:
            print("нет кейсов после фильтрации holdout/exclude")
        else:
            print("в evals.md не найдено кейсов формата '### Кейс N: ...'")
        return 2
    if any(not c["prompt"] for c in cases):
        print("empty prompt")
        return 2
    print(f"attempts per case: {args.repeat}")
    if holdout_path is not None:
        label = "holdout-only" if args.holdout_only else "holdout excluded"
        print(f"holdout: {label} · ids {len(holdout_ids)} · {Path(holdout_path)}")
    print(render_plan(args.skill, cases, args.model or "not selected", args.judge, args.run, args.timeout))
    if not args.run:
        print("wilson: null (попыток 0)")
        print("eval_stats: " + json.dumps({
            "cases": len(cases),
            "accepted": None,
            "attempts": 0,
            "passes": 0,
            "wilson_interval": None,
        }, ensure_ascii=False))
        return 0

    identity = run_identity(ROOT)
    batch = uuid.uuid4().hex[:12]
    out_dir = RESULTS / datetime.now().strftime("%Y-%m-%d")
    out_dir.mkdir(parents=True, exist_ok=True)
    TRACES.mkdir(parents=True, exist_ok=True)
    trace_file = TRACES / f"{datetime.now().strftime('%Y-%m-%d')}.jsonl"

    ran = ok = rubric_pass = 0
    case_passes = {case["n"]: 0 for case in cases}
    seconds = 0.0
    for index, case in enumerate(cases * args.repeat, 1):
        run_id = f"{batch}-{index}"
        sandbox, loaded = make_sandbox(args.skill)
        hashes, missing_hashes = skill_hash_report(loaded)
        try:
            fingerprint = input_digest(sandbox, case, args.timeout)
            stdout, stderr, code, elapsed, timed_out = run_opencode(case["prompt"], args.model, sandbox, args.timeout)
        finally:
            if not args.keep:
                shutil.rmtree(sandbox)
        stdout = stdout or ""
        stderr = stderr or ""
        ran += 1
        seconds += elapsed
        answer = extract_text(stdout).strip()
        exec_ok = code == 0 and not timed_out and bool(answer)
        if exec_ok:
            ok += 1
        usage = measured_usage(stdout)
        tokens_in, tokens_out = usage or (0, 0)
        judge_elapsed = 0
        judge, judge_raw, judge_exit = None, "", None
        judge_to = False
        if args.judge and exec_ok and case["expected"]:
            with tempfile.TemporaryDirectory(prefix="pw-judge-") as work:
                judge_raw, _, judge_exit, judge_elapsed, judge_to = run_opencode(
                    judge_prompt(case, answer), args.judge, work, args.timeout
                )
            if judge_exit == 0 and not judge_to:
                try:
                    candidate = json.loads(extract_text(judge_raw))
                except ValueError:
                    candidate = None
                if valid_judge(candidate, case["expected"]):
                    judge = candidate
                    rubric_pass += judge["verdict"] == "pass"

        seconds += judge_elapsed
        complete = exec_ok and (not args.judge or judge is not None)
        passed = complete and (judge is None or judge["verdict"] == "pass")
        if passed:
            case_passes[case["n"]] += 1
        gate = ("skip" if judge is None else "ok") if passed else "fail"
        outcome = "done" if passed else ("continue" if complete else "blocked")
        judge_usage = measured_usage(judge_raw) if judge_exit is not None else (0, 0)
        judge_ran = bool(args.judge) and judge_exit is not None
        cache = measured_cache(stdout)
        judge_cache = measured_cache(judge_raw) if judge_ran else None
        if judge_ran:
            cache_total = ((cache[0] + judge_cache[0], cache[1] + judge_cache[1])
                            if cache is not None and judge_cache is not None else None)
        else:
            cache_total = cache
        detail = measured_cache_detail(stdout)
        judge_detail = measured_cache_detail(judge_raw) if judge_ran else None
        if judge_ran:
            cache_ratio = _cache_ratio(
                (detail[0] + judge_detail[0], detail[1] + judge_detail[1],
                 detail[2] + judge_detail[2])
                if detail is not None and judge_detail is not None else None)
        else:
            cache_ratio = _cache_ratio(detail)
        usd = measured_usd(stdout, args.model)
        if judge_ran:
            judge_usd = measured_usd(judge_raw, args.judge)
            usd = usd + judge_usd if usd is not None and judge_usd is not None else None
        elapsed_ms = round(1000 * (elapsed + judge_elapsed))
        wilson = wilson_result(case_passes[case["n"]], args.repeat)
        trace = trace_record(args.skill, case, args.model, tokens_in, tokens_out, gate, outcome,
                              files_loaded=loaded, cache=cache_total, skill_hashes=hashes,
                              wilson=wilson)
        trace.update(identity)
        trace["cache_hit_ratio"] = cache_ratio
        trace["usd"] = usd
        trace["elapsed_ms"] = elapsed_ms
        trace["usage_known"] = usage is not None and judge_usage is not None and not (timed_out or judge_to)
        if missing_hashes:
            trace["skill_hash_errors"] = missing_hashes
        if judge_usage:
            trace["tokens_in"] += judge_usage[0]
            trace["tokens_out"] += judge_usage[1]
        with trace_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(trace, ensure_ascii=False) + "\n")
        if args.event_log:
            event_error = None
            if not exec_ok:
                event_error = "timeout" if timed_out else (stderr.strip()[:500] or f"exit {code}")
            event_log.append_event(
                args.event_log,
                run_end_event(run_id, args.skill, trace, hashes, event_error))
        record = {
            **identity,
            "gate": gate,
            "outcome": outcome,
            "run_id": run_id,
            "input_sha256": fingerprint,
            "skill": args.skill,
            "case": case["n"],
            "title": case["title"],
            "model": args.model,
            "judge": args.judge,
            "attempts": args.repeat,
            "passes": case_passes[case["n"]],
            "min_passes": args.min_passes,
            "wilson_interval": wilson,
            "exit": code,
            "timed_out": timed_out,
            "seconds": elapsed,
            "usage_known": usage is not None and not timed_out,
            "skill_hashes": hashes,
            "skill_hash_errors": missing_hashes,
            "cache_read_tokens": trace.get("cache_read_tokens"),
            "cache_write_tokens": trace.get("cache_write_tokens"),
            "cache_hit_ratio": cache_ratio,
            "usd": usd,
            "elapsed_ms": elapsed_ms,
            "judge_seconds": judge_elapsed,
            "judge_usage": judge_usage if judge_exit is not None else None,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "rubric": judge,
            "judge_exit": judge_exit,
            "judge_timed_out": judge_to,
            "judge_raw": judge_raw[:4000],
            "stdout": stdout,
            "stderr": stderr[-2000:],
        }
        safe_model = re.sub(r"[^A-Za-z0-9_.-]+", "_", args.model)
        record_path = out_dir / f"{args.skill}-{case['n']}-{safe_model}-{run_id}.json"
        record_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        rel_file = record_path.relative_to(ROOT).as_posix()
        append_stats(
            stats_row(args.skill, case, args.model, run_id, exec_ok,
                      trace["tokens_in"] if trace["usage_known"] else "—",
                      trace["tokens_out"] if trace["usage_known"] else "—",
                      elapsed + judge_elapsed, rel_file, judge)
        )
        resources = format_resources(
            (trace["tokens_in"], trace["tokens_out"]) if trace["usage_known"] else None,
            cache_total, usd, elapsed_ms)
        print(f"  кейс {case['n']}: {gate}/{outcome} · exit {code}{' (timeout)' if timed_out else ''} · {resources}")
    accepted = accepted_case_count(cases, case_passes, args.min_passes, args.repeat)
    needed = args.min_passes if args.min_passes else args.repeat
    passes_total = sum(case_passes.values())
    wilson_total = wilson_result(passes_total, ran)
    print(f"прогон: {ran} попыток, прогон ok {ok}, рубрика pass {rubric_pass}, {seconds:.0f}s")
    print(f"приёмка: {accepted}/{len(cases)} кейсов (нужно >= {needed} из {args.repeat} попыток)")
    print("приёмка правки - «не хуже и строго лучше» на одном наборе (skills\\eval-runner)")
    if wilson_total is None:
        print("wilson: null (попыток 0)")
    else:
        print(f"wilson: {passes_total}/{ran} · {wilson_total['low']:.4f}..{wilson_total['high']:.4f} "
              f"(z={wilson_total['z']})")
    print("eval_stats: " + json.dumps({
        "cases": len(cases),
        "accepted": accepted,
        "attempts": ran,
        "passes": passes_total,
        "wilson_interval": wilson_total,
    }, ensure_ascii=False))
    return 0 if accepted == len(cases) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
