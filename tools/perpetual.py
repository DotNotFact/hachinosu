"""Бесконечная задача качества: видимые раунды Tier 0 + жёсткий reviewer.

Запуск:
  python tools/perpetual.py run --rounds 3          # пилот, в foreground
  python tools/perpetual.py run --loop-config PATH # с конфигом Loop Engineering (loop.json)
  python tools/perpetual.py daemon                 # бесконечный цикл в фоне
  python tools/perpetual.py status                  # heartbeat/pid
  python tools/perpetual.py stop                    # стоп-файл + terminate
  python tools/perpetual.py dashboard               # перестроить local/perpetual-quality.html

Конфиг Loop Engineering: state/tasks/perpetual/loop.json (по умолчанию, если
файл есть) или --loop-config PATH; при наличии конфига или --loop-control
подключается tools/loop_control.py (журнал попыток и остановка на
BLOCKED/REJECTED/ERROR). Без файла и флага поведение прежнее.

Правило: runner НЕ правит проект, НЕ коммитит, НЕ включает hachi loop.
Пишет только local/ и state/tasks/perpetual/perpetual-rounds.jsonl.
Дедупликация находок между раундами: new_findings считает только действительно
новые находки (ключ = sha256(lane|severity|claim)), повторные попадают в
repeated_findings; виденные ключи лежат в state/tasks/perpetual/findings-seen.json
(атомарная запись, cap 10000, битый файл = fail-open). Стоп-правило «пустых
раундов» считает раунды без новых находок.
Reviewer (Basalt /v1/chat/completions) — только чтение, JSON-ответ
валидируется; невалидный ответ = gate fail, а не «работает».
"""
import argparse
import hashlib
import html
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

_TOOLS = str(Path(__file__).resolve().parent)
if _TOOLS not in sys.path:
    sys.path.insert(0, _TOOLS)

import loop_config
import loop_control
import model_registry
import provider_retry
import transcript_queue

ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / "local"
STATE = ROOT / "state" / "tasks" / "perpetual"
ROUNDS = STATE / "perpetual-rounds.jsonl"
QUEUE = STATE / "transcript-claims.jsonl"
TASK_GATE = STATE / "task-gate.jsonl"
LOOP_CONFIG = STATE / "loop.json"
SEEN_FINDINGS = STATE / "findings-seen.json"
SEEN_FINDINGS_CAP = 10000
HEARTBEAT = LOCAL / "perpetual-heartbeat.json"
PIDFILE = LOCAL / "perpetual.pid"
STOPFILE = LOCAL / "perpetual.stop"
DASHBOARD = LOCAL / "perpetual-quality.html"
LOGFILE = LOCAL / "perpetual.log"
LANES = ("claims", "counts", "backlog", "transcripts", "queue", "reviewer")
_ROUND_META = None
_ROUND_HOOK = None
EXTERNAL_FIRST = {"knowledge", "plans", "docs", "tasks", "external-pack", "reading", ".github", "archive"}


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def classify_missing(missing):
    """Внешний источник (прежние репозитории) vs внутренний путь."""
    first = re.split(r"[\\/]", missing.strip())[0]
    if first in EXTERNAL_FIRST or "knowledge" in missing or "external" in missing.lower():
        return "external"
    return "internal"


def parse_backlog(text):
    rows = []
    for m in re.finditer(r"^\| (\d+) \| ([^|]+?) \| ([^|]+?) \| ([^|]+?) \|", text, re.M):
        rows.append({"n": int(m.group(1)), "title": m.group(2).strip(),
                     "status": m.group(3).strip(), "next": m.group(4).strip()})
    return rows


def validate_reviewer(raw):
    """Строгий JSON reviewer'а. Любое отклонение — ValueError, не «ok»."""
    text = raw.strip()
    if not text.startswith("{"):
        # Модель обернула JSON в прозу/флаги — берём первый {...} целиком.
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("no JSON object")
        text = text[start:end + 1]
    obj = json.loads(text)
    if not isinstance(obj, dict) or obj.get("verdict") not in ("needs-proof", "ok-with-proof", "broken"):
        raise ValueError("bad verdict")
    if not isinstance(obj.get("findings"), list) or not obj["findings"]:
        raise ValueError("no findings")
    for f in obj["findings"]:
        if not isinstance(f, dict) or f.get("severity") not in ("КРИТ", "СУЩ", "МЕЛ"):
            raise ValueError("bad finding")
        if not str(f.get("claim", "")).strip() or not str(f.get("evidence", f.get("evidence_needed", ""))).strip():
            raise ValueError("finding without claim/evidence")
    return obj


def actual_counts(root=ROOT):
    root = Path(root)
    return {
        "skills": len([p for p in (root / "skills").iterdir() if p.is_dir() and (p / "SKILL.md").exists()]),
        "evals": len(list((root / "skills").glob("*/evals.md"))),
        "rules": len(list((root / "rules").rglob("*.md"))),
        "wiki": len(list((root / "wiki").glob("*.md"))),
        "agents": len(list((root / "agents").glob("*.md"))),
    }


def read_rounds():
    if not ROUNDS.exists():
        return []
    try:
        lines = ROUNDS.read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return []
    rows = []
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def append_round(rec):
    STATE.mkdir(parents=True, exist_ok=True)
    with ROUNDS.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def heartbeat(state, round_no, lane, pid, reason=""):
    LOCAL.mkdir(parents=True, exist_ok=True)
    payload = {"ts": now_iso(), "state": state, "round": round_no, "lane": lane, "pid": pid}
    if reason:
        payload["reason"] = reason
    HEARTBEAT.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


@contextmanager
def _round_meta(meta):
    """Attach loop metadata to the round record built inside run_one."""
    global _ROUND_META
    previous = _ROUND_META
    _ROUND_META = meta
    try:
        yield
    finally:
        _ROUND_META = previous


@contextmanager
def _round_hook(hook):
    """Let cmd_run enrich the round record before run_one appends it."""
    global _ROUND_HOOK
    previous = _ROUND_HOOK
    _ROUND_HOOK = hook
    try:
        yield
    finally:
        _ROUND_HOOK = previous


LIVE_WINDOW_SECONDS = 900
REVIEW_TIMEOUT = 600.0


def child_process_kwargs():
    """Скрыть консольное окно у дочерних процессов detached-демона на Windows."""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def _pid_exists(pid):
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def process_command_line(pid):
    """Командная строка процесса (Windows: Get-CimInstance; POSIX: /proc) или None."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    if os.name == "nt":
        executable = shutil.which("powershell") or shutil.which("pwsh")
        if not executable:
            return None
        script = ("[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                  f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}' "
                  "-ErrorAction SilentlyContinue).CommandLine")
        try:
            proc = subprocess.run(
                [executable, "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                **child_process_kwargs())
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        return (proc.stdout or "").strip() or None
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    if not raw:
        return None
    return raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip() or None


def is_perpetual_process(pid):
    """True только для живого процесса perpetual.py, а не переиспользованного PID."""
    if not _pid_exists(pid):
        return False
    command = process_command_line(pid)
    return bool(command and "perpetual.py" in command.lower())


def pid_alive(pid):
    """Имя сохранено для совместимости: живой процесс perpetual.py (PID + принадлежность)."""
    return is_perpetual_process(pid)


def heartbeat_state(hb, errors=None):
    """Return (state, age_seconds, process_alive, live) from a heartbeat dict."""
    if not isinstance(hb, dict):
        if errors is not None:
            errors.append("heartbeat:TypeError")
        hb = {}
    raw_state = _text(hb.get("state"), 20) or "unknown"
    pid = _integer(hb.get("pid"))
    alive = pid_alive(pid) if pid is not None else False
    age = None
    try:
        timestamp = datetime.strptime(str(hb["ts"]), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        age = round((datetime.now(timezone.utc) - timestamp).total_seconds(), 1)
    except (KeyError, TypeError, ValueError) as exc:
        if errors is not None:
            errors.append(f"heartbeat:{type(exc).__name__}")
    if raw_state != "running":
        state, live = raw_state, False
    elif pid is None:
        state, live = "unknown", False
    elif not alive:
        state, live = "exited", False
    elif age is None or age < 0 or age > LIVE_WINDOW_SECONDS:
        state, live = "stale", False
    else:
        state, live = "running", True
    return state, age, alive, live


def lane_claims(round_no, root=ROOT):
    root = Path(root)
    files = sorted((root / "wiki").glob("*.md"))
    if not files:
        return [{"severity": "КРИТ", "claim": "claims: каталог wiki пуст",
                 "evidence": "wiki/*.md"}], "fail"
    batch = [files[(round_no * 3 + i) % len(files)] for i in range(3)]
    findings = []
    for f in batch:
        try:
            r = subprocess.run([sys.executable, "-X", "utf8", str(root / "tools/claims-check.py"), str(f),
                                 "--roots", str(root)], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=30,
                                **child_process_kwargs())
        except (OSError, subprocess.SubprocessError) as exc:
            findings.append({"severity": "КРИТ", "claim": f"{f.name}: claims-check не запустился",
                             "evidence": type(exc).__name__})
            continue
        if r.returncode == 0:
            continue
        parsed = 0
        for line in (r.stdout or "").splitlines():
            m = line.strip()
            if m.startswith("- "):
                parsed += 1
                findings.append({"severity": "СУЩ" if classify_missing(m[2:]) == "internal" else "МЕЛ",
                                 "claim": f"{f.name}: пропущенный путь {m[2:]}",
                                 "evidence": f"claims-check exit {r.returncode}, класс {classify_missing(m[2:])}"})
        if not parsed:
            detail = (r.stderr or "").strip() or (r.stdout or "").strip()
            detail = detail.splitlines()[0][:160] if detail else "stdout/stderr пусты"
            findings.append({"severity": "КРИТ",
                             "claim": f"{f.name}: claims-check exit {r.returncode} без разбираемого вывода",
                             "evidence": detail})
    return findings, "fail" if any(f["severity"] in ("КРИТ", "СУЩ") for f in findings) else "ok"


def lane_counts(root=ROOT):
    root = Path(root)
    try:
        c = actual_counts(root)
    except OSError as exc:
        return [{"severity": "КРИТ", "claim": "counts: не удалось посчитать файлы",
                 "evidence": type(exc).__name__}], "fail"
    findings = []
    try:
        readme = (root / "README.md").read_text(encoding="utf-8")
    except OSError as exc:
        findings.append({"severity": "КРИТ", "claim": "README: не удалось прочитать README.md",
                         "evidence": type(exc).__name__})
    else:
        m = re.search(
            r"(\d+)\s+скилл\w*\s*·\s*(\d+)\s+eval-набор\w*\s*·\s*(\d+)\s+рол\w*\s+агентов\s*·\s*"
            r"(\d+)\s+правил\w*\s*·\s*(\d+)\s+страниц\w*\s+wiki", readme)
        if not m:
            findings.append({"severity": "КРИТ", "claim": "README: не найдена строка счётчиков",
                             "evidence": "нужен формат: N скиллов · N eval-наборов · N ролей агентов · N правила · N страниц wiki"})
        else:
            readme_counts = {
                "skills": int(m.group(1)), "evals": int(m.group(2)), "agents": int(m.group(3)),
                "rules": int(m.group(4)), "wiki": int(m.group(5)),
            }
            if readme_counts != c:
                findings.append({"severity": "КРИТ", "claim": "README: счётчики не совпадают с ФС",
                                 "evidence": f"README {readme_counts} vs ФС {c}"})
    try:
        version = (root / "VERSION").read_text(encoding="utf-8").strip()
    except OSError as exc:
        findings.append({"severity": "КРИТ", "claim": "VERSION: не удалось прочитать VERSION",
                         "evidence": type(exc).__name__})
    else:
        try:
            changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
        except OSError as exc:
            findings.append({"severity": "КРИТ", "claim": "CHANGELOG: не удалось прочитать CHANGELOG.md",
                             "evidence": type(exc).__name__})
        else:
            if f"## {version} " not in changelog and f"## {version}·" not in changelog:
                findings.append({"severity": "СУЩ", "claim": f"CHANGELOG: нет раздела {version}",
                                 "evidence": "сравнение заголовков CHANGELOG.md и VERSION"})
    return findings, "ok" if not findings else "fail"


VALID_BACKLOG_STATUSES = ("done", "todo", "в работе", "частично", "блок", "решение владельца",
                            "локально пройдено", "отложено")


def lane_backlog(root=ROOT):
    rows = parse_backlog((Path(root) / "wiki/backlog.md").read_text(encoding="utf-8"))
    findings = []
    numbers = [r["n"] for r in rows]
    duplicates = sorted({n for n in numbers if numbers.count(n) > 1})
    if duplicates:
        findings.append({"severity": "СУЩ", "claim": "бэклог: повторяются номера",
                         "evidence": ", ".join(str(n) for n in duplicates[:10])})
    if numbers:
        missing = sorted(set(range(1, max(numbers) + 1)) - set(numbers))
        if missing:
            findings.append({"severity": "СУЩ", "claim": "бэклог: пропущены номера",
                             "evidence": ", ".join(str(n) for n in missing[:10])})
    for r in rows:
        status = r["status"].lower()
        if not any(status == item or status.startswith(item + " ") for item in VALID_BACKLOG_STATUSES):
            findings.append({"severity": "СУЩ", "claim": f"бэклог №{r['n']}: неизвестный статус",
                             "evidence": r["status"]})
        if status == "todo" and len(r["next"]) < 20:
            findings.append({"severity": "СУЩ", "claim": f"бэклог №{r['n']}: todo без следующего шага",
                             "evidence": f"next={r['next']!r}"})
    return findings, "ok" if not findings else "fail"


def lane_transcripts():
    base = ROOT / "inbox/transcribers/md"
    if not base.exists():
        return [{"severity": "КРИТ", "claim": "источники: каталог отсутствует", "evidence": "inbox/transcribers/md"} ], "fail"
    files = sorted(p.relative_to(base).as_posix() for p in base.rglob("*.md"))
    index = ROOT / "inbox/transcribers/INDEX.md"
    if not index.exists():
        return [{"severity": "СУЩ", "claim": "источники: нет INDEX.md", "evidence": "inbox/transcribers/INDEX.md"}], "fail"
    indexed = set(re.findall(r"`md/([^`]+)`", index.read_text(encoding="utf-8")))
    unindexed = [f for f in files if f not in indexed]
    findings = [{"severity": "СУЩ", "claim": f"источники: {len(unindexed)} файлов вне индекса",
                 "evidence": ", ".join(unindexed[:5])}] if unindexed else []
    return findings, "ok" if not findings else "fail"


def lane_queue(root=ROOT, seconds=300):
    root = Path(root)
    state = root / "state" / "tasks" / "perpetual"
    queue_path = state / "transcript-claims.jsonl"
    try:
        if (root / "inbox" / "transcribers" / "md").is_dir():
            transcript_queue.build_queue(root, queue_path)
        claim = transcript_queue.next_claim(queue_path, require_contract=True)
    except (OSError, TypeError, ValueError) as exc:
        return [{"severity": "КРИТ", "claim": "queue: не удалось прочитать/построить очередь",
                 "evidence": type(exc).__name__}], "fail"
    if claim is None:
        return [], "ok"
    claim_id = str(claim.get("id", "?"))
    source = f"{claim.get('source', '?')}:{claim.get('line', '?')} [{claim.get('timecode', '?')}]"
    try:
        result = transcript_queue.run_bounded(root, queue_path, rounds=1, seconds=seconds,
                                             require_contract=True)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        return [{"severity": "КРИТ",
                 "claim": f"queue: ошибка контракта claim {claim_id} ({source})",
                 "evidence": type(exc).__name__}], "fail"
    if result.get("gate") == "ok":
        return [], "ok"
    records = result.get("records") or []
    reason = next((row.get("reason") or row.get("gate") for row in records), "blocked")
    return [{"severity": "СУЩ",
             "claim": f"queue: claim {claim_id} не прошёл gate ({source})",
             "evidence": f"gate={result.get('gate', 'blocked')}, reason={reason}"}], "fail"


def pick_model(want, errors=None):
    if want != "auto":
        return want
    conn = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", 8090, timeout=5)
        conn.request("GET", "/v1/models")
        data = json.loads(conn.getresponse().read())
        rows = data.get("data", []) if isinstance(data, dict) else []
        for m in rows:
            if isinstance(m, dict) and isinstance(m.get("status"), dict) and m["status"].get("value") == "loaded":
                return m["id"]
    except (OSError, ValueError, TypeError, http.client.HTTPException) as exc:
        message = f"{type(exc).__name__}: {str(exc)[:120]}"
        if isinstance(errors, list):
            errors.append(message)
        print(f"pick_model: Basalt unavailable ({message}); fallback qwen4-35b-a3b", file=sys.stderr)
    finally:
        if conn is not None:
            conn.close()
    return "qwen4-35b-a3b"


def _usage_metrics(usage):
    """Extract optional cache/usd counters from a provider usage object, else None."""
    usage = usage if isinstance(usage, dict) else {}
    details = usage.get("prompt_tokens_details", usage.get("input_tokens_details"))
    details = details if isinstance(details, dict) else {}
    cache_read = details.get("cached_tokens")
    if cache_read is None:
        cache_read = usage.get("cache_read_input_tokens", usage.get("cache_read_tokens"))
    cache_write = usage.get("cache_creation_input_tokens", usage.get("cache_write_tokens"))
    usd = usage.get("cost", usage.get("usd"))
    valid = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None
    return {"cache_read_tokens": valid(cache_read), "cache_write_tokens": valid(cache_write),
            "usd": valid(usd)}


def _review_usage(usage):
    """Keep provider counts independent of verdict validity. Never infer a missing side."""
    usage = usage if isinstance(usage, dict) else {}
    if "prompt_tokens" in usage or "completion_tokens" in usage:
        keys = ("prompt_tokens", "completion_tokens")
    else:
        keys = ("input_tokens", "output_tokens")
    incoming, outgoing = (_integer(usage.get(key)) for key in keys)
    return {"tokens_in": incoming, "tokens_out": outgoing,
            "usage_known": incoming is not None and outgoing is not None,
            **_usage_metrics(usage)}


def _round_tokens(row):
    if row.get("usage_known") is not True:
        return None
    incoming, outgoing = _integer(row.get("tokens_in")), _integer(row.get("tokens_out"))
    return None if incoming is None or outgoing is None else incoming + outgoing


def lane_reviewer(round_no, model, timeout=REVIEW_TIMEOUT):
    files = sorted((ROOT / "wiki").glob("*.md"))
    extra = {"model": model, "tool_calls": 0, **_review_usage(None)}
    if not files:
        return [{"severity": "КРИТ", "claim": "reviewer: каталог wiki пуст",
                 "evidence": "wiki/*.md"}], "fail", extra
    target = files[round_no % len(files)]
    extra["file"] = target.name
    try:
        # Качество важнее скорости: максимальный reasoning, бюджет отделен от
        # ответа (reasoning_budget_tokens < max_tokens — иначе ответ обрежется).
        excerpt = "\n".join(target.read_text(encoding="utf-8").splitlines()[:20])
        prompt = ("Враждебный ревьюер. Начало файла " + target.name +
                  ". Максимум 5 находок: утверждение без доказательства в тексте. "
                  "Не хвали. Ответь ТОЛЬКО JSON, без прозы: "
                  '{"verdict":"needs-proof|ok-with-proof|broken","findings":[{"severity":"КРИТ|СУЩ|МЕЛ","claim":"...","evidence":"что не доказано"}]}'
                  "\n---\n" + excerpt)
        body = {"model": model, "temperature": 0.15, "max_tokens": 4096,
                "reasoning_effort": "max", "reasoning_budget_tokens": 2048,
                "messages": [{"role": "user", "content": prompt}]}
        payload = json.dumps(body).encode()

        def request(attempt_timeout):
            extra["tool_calls"] += 1
            with closing(http.client.HTTPConnection("127.0.0.1", 8090, timeout=attempt_timeout)) as conn:
                try:
                    # Here a failed connection guarantees the POST was never sent.
                    conn.connect()
                except OSError as error:
                    if not provider_retry.is_transient_connection_error(error):
                        raise
                    raise provider_retry.RetryableProviderError(error) from error
                conn.request("POST", "/v1/chat/completions", payload, {"Content-Type": "application/json"})
                with closing(conn.getresponse()) as response:
                    if response.status == 200:
                        return response.read(262144)
                    error = ValueError(f"Basalt HTTP {response.status}")
                    if response.status == 429:
                        raise provider_retry.RetryableProviderError(error, response.getheader("Retry-After"))
                    raise error

        result = json.loads(provider_retry.call_with_retry(request, timeout))
        if not isinstance(result, dict):
            raise ValueError("invalid response object")
        extra.update(_review_usage(result.get("usage")))
        choice = result["choices"][0]
        if choice["finish_reason"] != "stop":
            raise ValueError(f"finish_reason={choice['finish_reason']}")
        content = choice["message"]["content"]
        if not isinstance(content, str):
            raise ValueError("invalid reviewer content")
        verdict = validate_reviewer(content)
        findings = [{"severity": f["severity"], "claim": f["claim"],
                     "evidence": f.get("evidence", f.get("evidence_needed", ""))} for f in verdict["findings"]]
        return findings, ("ok" if verdict["verdict"] == "ok-with-proof" else "fail"), extra
    except (OSError, ValueError, TypeError, KeyError, IndexError, http.client.HTTPException) as err:
        reason = type(err).__name__
        if isinstance(err, TimeoutError):
            why = f"таймаут {timeout:g} с"
        else:
            why = str(err)[:160] or reason
        return [{"severity": "КРИТ", "claim": f"reviewer: модель не дала валидный вердикт ({reason})",
                 "evidence": f"{why}; нет JSON по схеме; работа не засчитана"}], "fail", extra


def finding_key(lane, finding):
    """Устойчивый ключ находки: lane + severity + нормализованный claim (sha256).

    Невалидная находка (не dict или пустой claim) -> None: такая находка
    всегда считается новой, ключ для неё не сохраняется.
    """
    if not isinstance(finding, dict):
        return None
    claim = re.sub(r"\s+", " ", str(finding.get("claim", ""))).strip()
    if not claim:
        return None
    raw = f"{lane}|{finding.get('severity', '')}|{claim}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def load_seen_findings(path=None):
    """Виденные ключи находок; битый файл/схема -> пустой список (fail-open)."""
    path = SEEN_FINDINGS if path is None else Path(path)
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(obj, dict) or obj.get("schema") != 1:
        return []
    keys = obj.get("keys")
    if not isinstance(keys, list):
        return []
    return [key for key in keys if isinstance(key, str) and key]


def save_seen_findings(keys, path=None):
    """Атомарная запись виденных ключей с вытеснением старых (cap)."""
    path = SEEN_FINDINGS if path is None else Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"schema": 1, "keys": keys[-SEEN_FINDINGS_CAP:]},
                              ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def dedup_findings(findings, lane, seen):
    """Разделяет находки на новые и повторные; возвращает (new_count, new_keys).

    Находки без валидного claim всегда считаются новыми и ключа не имеют.
    """
    seen_set = set(seen)
    new_keys = []
    count = 0
    for finding in findings:
        key = finding_key(lane, finding)
        if key is None:
            count += 1
            continue
        if key in seen_set:
            continue
        seen_set.add(key)
        new_keys.append(key)
        count += 1
    return count, new_keys


def run_one(round_no, lane, model, review_timeout=REVIEW_TIMEOUT):
    started = time.monotonic()
    heartbeat("running", round_no, lane, os.getpid())
    extra = {}
    try:
        if lane == "claims":
            findings, gate = lane_claims(round_no)
        elif lane == "counts":
            findings, gate = lane_counts()
        elif lane == "backlog":
            findings, gate = lane_backlog()
        elif lane == "transcripts":
            findings, gate = lane_transcripts()
        elif lane == "queue":
            findings, gate = lane_queue()
        elif review_timeout == REVIEW_TIMEOUT:
            findings, gate, extra = lane_reviewer(round_no, model)
        else:
            findings, gate, extra = lane_reviewer(round_no, model, timeout=review_timeout)
    except (OSError, ValueError, TypeError, KeyError, ZeroDivisionError) as exc:
        findings = [{"severity": "КРИТ",
                      "claim": f"{lane}: полоса упала ({type(exc).__name__})",
                      "evidence": str(exc)[:200] or type(exc).__name__}]
        gate = "fail"
        extra = {}
    if any(isinstance(f, dict) and f.get("severity") in ("КРИТ", "СУЩ") for f in findings):
        gate = "fail"
    seen = load_seen_findings()
    new_count, new_keys = dedup_findings(findings, lane, seen)
    if new_keys:
        try:
            save_seen_findings(seen + new_keys)
        except OSError as exc:
            print(f"findings-seen не сохранён: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
    rec = {"ts": now_iso(), "round": round_no, "lane": lane, "gate": gate,
           "outcome": "continue" if gate == "ok" else "blocked",
           "elapsed_ms": round(1000 * (time.monotonic() - started)),
           "findings": findings, "new_findings": new_count,
           "repeated_findings": len(findings) - new_count,
           "model": extra.get("model", "tier0"), "tokens_in": extra.get("tokens_in", 0),
           "tokens_out": extra.get("tokens_out", 0), "usage_known": extra.get("usage_known", False),
           "cache_read_tokens": extra.get("cache_read_tokens"),
           "cache_write_tokens": extra.get("cache_write_tokens"),
           "usd": extra.get("usd"),
           "files_examined": [extra["file"]] if extra.get("file") else [],
           "tool_calls": extra.get("tool_calls", 3 if lane == "claims" else 0)}
    if isinstance(_ROUND_META, dict):
        rec.update(_ROUND_META)
    if callable(_ROUND_HOOK):
        _ROUND_HOOK(rec)
    append_round(rec)
    render_dashboard()
    tokens = _round_tokens(rec)
    tokens_text = str(tokens) if tokens is not None else "unknown"
    cache_text = (str(rec["cache_read_tokens"])
                   if rec.get("cache_read_tokens") is not None else "unknown")
    usd_text = str(rec["usd"]) if rec.get("usd") is not None else "unknown"
    print(f"round {round_no} [{lane}] gate={gate} findings={len(findings)} "
          f"new={new_count} repeated={len(findings) - new_count} "
          f"tokens={tokens_text} cache={cache_text} usd={usd_text} "
          f"elapsed_ms={rec['elapsed_ms']}", flush=True)
    return rec


def render_dashboard():
    rows = [row for row in read_rounds() if isinstance(row, dict)]
    hb = {}
    heartbeat_error = ""
    if HEARTBEAT.exists():
        try:
            hb = json.loads(HEARTBEAT.read_text(encoding="utf-8"))
            if not isinstance(hb, dict):
                raise TypeError("heartbeat is not object")
        except (OSError, TypeError, ValueError) as exc:
            heartbeat_error = type(exc).__name__
            hb = {}
    hb_errors = []
    if hb:
        state, age, alive, is_live = heartbeat_state(hb, hb_errors)
    else:
        state, age, alive, is_live = "unknown", None, False, False
    live = "РАБОТАЕТ" if is_live else f"ОСТАНОВЛЕНО / {state.upper()}"
    if heartbeat_error:
        hb_errors.append(heartbeat_error)
    by_lane = {}
    sev = {}
    for r in rows:
        lane = _text(r.get("lane"), 40) or "—"
        by_lane[lane] = by_lane.get(lane, 0) + 1
        findings = r.get("findings")
        if isinstance(findings, list):
            for f in findings:
                if isinstance(f, dict):
                    severity = _text(f.get("severity"), 20) or "?"
                    sev[severity] = sev.get(severity, 0) + 1

    def token_cell(row):
        value = _round_tokens(row)
        return value if value is not None else "—"

    table = "".join(
        f"<tr><td>{html.escape(str(r.get('round', '—')))}</td>"
        f"<td>{html.escape(str(r.get('lane', '—')))}</td>"
        f"<td>{html.escape(str(r.get('gate', '—')))}</td>"
        f"<td>{html.escape(str(r.get('new_findings', 0)))}</td>"
        f"<td>{html.escape(str(r.get('elapsed_ms', 0)))}ms</td>"
        f"<td>{html.escape(str(r.get('model', '—')))}</td>"
        f"<td>{token_cell(r)}</td></tr>"
        for r in reversed(rows[-25:]))
    last_findings = ""
    if rows:
        last_list = rows[-1].get("findings")
        items = [f for f in last_list if isinstance(f, dict)] if isinstance(last_list, list) else []
        if items:
            last_findings = "<ul>" + "".join(
                f"<li>[{html.escape(str(f.get('severity', '')))}] "
                f"{html.escape(str(f.get('claim', '')))} — "
                f"{html.escape(str(f.get('evidence', '')))}</li>"
                for f in items) + "</ul>"
        else:
            last_findings = "<p>Находок в последнем раунде нет.</p>"
    heartbeat_errors_html = (
        f"<p class='bad'>Heartbeat error: {html.escape(', '.join(hb_errors))}</p>"
        if hb_errors else "")
    DASHBOARD.parent.mkdir(parents=True, exist_ok=True)
    DASHBOARD.write_text(
        "<!doctype html><html lang='ru'><meta charset='utf-8'>"
        "<meta http-equiv='refresh' content='5'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<title>Perpetual Quality — живой цикл</title>"
        "<style>body{margin:auto;max-width:980px;padding:4vw;font:16px/1.45 system-ui}"
        "table{width:100%;border-collapse:collapse}td,th{border-bottom:1px solid #999;padding:6px;text-align:left}"
        ".live{font-weight:700;color:#006a61}.bad{color:#b00020}</style>"
        f"<h1>Бесконечная задача качества</h1><p class='live'>Статус: {live}</p>"
        f"<p>Heartbeat: {html.escape(str(hb.get('ts', '—')))} · PID: {html.escape(str(hb.get('pid', '—')))} · "
        f"Раунд: {html.escape(str(hb.get('round', '—')))} · Полоса: {html.escape(str(hb.get('lane', '—')))}</p>"
        f"{heartbeat_errors_html}"
        f"<p>Раундов: {len(rows)} · По полосам: {html.escape(json.dumps(by_lane, ensure_ascii=False))} · "
        f"Находки по тяжести: {html.escape(json.dumps(sev, ensure_ascii=False))}</p>"
        f"<h2>Последний раунд</h2>{last_findings}"
        f"<h2>Последние 25 раундов</h2>"
        f"<table><tr><th>№</th><th>Полоса</th><th>Гейт</th><th>Находок</th><th>Время</th><th>Модель</th><th>Токены</th></tr>{table}</table>"
        "<p>Runner не правит проект и не коммитит. «Gate ok» — только что проверка выполнилась; "
        "качество ответа моделью не доказывается.</p></html>",
        encoding="utf-8")


def _validate_run_options(args):
    rounds = getattr(args, "rounds", 0)
    delay = getattr(args, "delay", 0)
    stop_after_empty = getattr(args, "stop_after_empty", 0)
    review_timeout = getattr(args, "review_timeout", REVIEW_TIMEOUT)
    if rounds is not None and rounds < 0:
        print("--rounds must be >= 0", file=sys.stderr)
        return False
    if delay < 0:
        print("--delay must be >= 0", file=sys.stderr)
        return False
    if stop_after_empty is not None and stop_after_empty < 0:
        print("--stop-after-empty must be >= 0", file=sys.stderr)
        return False
    if review_timeout <= 0:
        print("--review-timeout must be > 0", file=sys.stderr)
        return False
    return True


def _load_loop_config(args):
    """Return (config, config_path); an explicit missing path is an error."""
    explicit = getattr(args, "loop_config", None)
    if explicit:
        path = Path(explicit)
        if not path.is_file():
            raise ValueError(f"loop config not found: {path}")
        return loop_config.load_config(path), path
    if LOOP_CONFIG.is_file():
        return loop_config.load_config(LOOP_CONFIG), LOOP_CONFIG
    return loop_config.default_config(), None


def _resolve_loop_path(value):
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


def _loop_dir_for(config):
    journal = config["persistence"]["journal"]
    if journal == loop_config.DEFAULT_CONFIG["persistence"]["journal"]:
        return Path(ROUNDS).parent / "loop"
    return _resolve_loop_path(journal)


def _write_loop_config_snapshot(loop_dir, config, config_path):
    directory = Path(loop_dir)
    directory.mkdir(parents=True, exist_ok=True)
    snapshot = {
        "schema": loop_config.SCHEMA_VERSION,
        "ts": now_iso(),
        "path": str(config_path) if config_path is not None else None,
        "exists": config_path is not None,
        "autonomy_level": config["autonomy_level"],
        "config": config,
    }
    target = directory / "config.json"
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=1) + "\n",
                    encoding="utf-8")
    os.replace(tmp, target)


def _clean_text(value, limit):
    text = "".join(ch if ch.isprintable() else " " for ch in str(value or ""))
    return text.strip()[:limit]


def _failure_signature(rec):
    findings = rec.get("findings") if isinstance(rec.get("findings"), list) else []
    items = []
    for finding in findings:
        if isinstance(finding, dict):
            items.append([
                str(finding.get("severity", "")),
                str(finding.get("claim", "")),
                str(finding.get("evidence", "")),
            ])
    if not items:
        items = [["gate", str(rec.get("gate", "fail"))]]
    items.sort()
    raw = json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return "sig-" + hashlib.sha256(raw).hexdigest()[:16]


def _round_failure_reason(rec, round_no, lane):
    findings = rec.get("findings") if isinstance(rec.get("findings"), list) else []
    first = ""
    for finding in findings:
        if isinstance(finding, dict) and str(finding.get("claim", "")).strip():
            first = str(finding.get("claim")).strip()
            break
    text = (f"round {round_no} lane={lane} gate={rec.get('gate', 'fail')} "
            f"findings={len(findings)}")
    if first:
        text += f": {first}"
    return _clean_text(text, 500)


def _archive_loop(control):
    directory = Path(control.dir)
    archive = directory / "archive"
    archive.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    for name in (loop_control.JOURNAL_NAME, loop_control.STATE_NAME):
        source = directory / name
        if not source.exists():
            continue
        target = archive / f"{stamp}-{name}"
        index = 1
        while target.exists():
            target = archive / f"{stamp}-{index}-{name}"
            index += 1
        os.replace(source, target)


def _loop_begin_round(control, round_no, lane):
    if not control.journal_path.exists():
        control.init()
    state = control.status()
    if state["status"] in loop_control.HALTED_STATES:
        return state
    if state["status"] == "PASSED":
        state = control.record(
            "ACCEPTED",
            reason=f"round {round_no}: previous loop passed (risk=low)")
    if state["status"] == "ACCEPTED":
        _archive_loop(control)
        control.init()
        state = control.status()
    if state["status"] == "QUEUED":
        state = control.record("RUNNING", reason=f"round {round_no} lane={lane}")
    status = state["status"]
    if status == "RUNNING":
        state = control.record("VERIFYING", reason=f"round {round_no} lane={lane}")
    elif status == "REPAIR":
        state = control.record(
            "VERIFYING", reason=f"round {round_no} lane={lane} repair")
    return state


def _loop_finish_round(control, rec, round_no, lane):
    elapsed_ms = rec.get("elapsed_ms", 0)
    seconds = (max(0.0, float(elapsed_ms)) / 1000.0
               if isinstance(elapsed_ms, (int, float))
               and not isinstance(elapsed_ms, bool) else 0.0)
    tokens = _round_tokens(rec) or 0
    if rec.get("gate") == "ok":
        state = control.record(
            "PASSED", reason=f"round {round_no} lane={lane} gate=ok",
            seconds=seconds, tokens=tokens)
        if state["status"] == "PASSED":
            state = control.record(
                "ACCEPTED",
                reason=f"round {round_no} accepted (risk=low)",
                seconds=0, tokens=0)
        return state
    return control.record(
        "REPAIR", failure_signature=_failure_signature(rec),
        reason=_round_failure_reason(rec, round_no, lane),
        seconds=seconds, tokens=tokens)


def _resolve_max_rounds(raw_rounds, cfg_rounds):
    if raw_rounds is None:
        return cfg_rounds if cfg_rounds is not None else 3
    cli_limit = None if raw_rounds == 0 else raw_rounds
    if cfg_rounds is None:
        return cli_limit
    if cli_limit is None:
        return cfg_rounds
    return min(cfg_rounds, cli_limit)


def _resolve_max_empty(raw_empty, cfg_empty):
    cfg_limit = cfg_empty if cfg_empty else None
    if raw_empty is None:
        return cfg_limit if cfg_limit is not None else 2
    cli_limit = raw_empty if raw_empty else None
    if cfg_limit is None:
        return cli_limit if cli_limit is not None else 0
    if cli_limit is None:
        return cfg_limit
    return min(cfg_limit, cli_limit)


def cmd_run(args):
    global ROUNDS
    if not _validate_run_options(args):
        return 2
    try:
        config, config_path = _load_loop_config(args)
    except ValueError as exc:
        print(f"loop config error: {exc}", file=sys.stderr)
        return 2
    loop_control_enabled = (config_path is not None
                             or bool(getattr(args, "loop_control", False)))
    original_rounds = ROUNDS
    if (config_path is not None
            and config["persistence"]["rounds"]
            != loop_config.DEFAULT_CONFIG["persistence"]["rounds"]):
        ROUNDS = _resolve_loop_path(config["persistence"]["rounds"])
    try:
        return _run_with_config(
            args, config, config_path, loop_control_enabled)
    finally:
        ROUNDS = original_rounds


def _run_with_config(args, config, config_path, loop_control_enabled):
    if STOPFILE.exists():
        STOPFILE.unlink()
    stop_rules = config["stop_rules"]
    cfg_rounds = stop_rules.get("max_rounds")
    cfg_empty = stop_rules.get("max_empty_rounds")
    cfg_wall = stop_rules.get("max_wall_seconds")
    cfg_tokens = stop_rules.get("max_tokens")
    max_rounds = _resolve_max_rounds(getattr(args, "rounds", None), cfg_rounds)
    max_empty = _resolve_max_empty(
        getattr(args, "stop_after_empty", None), cfg_empty)

    control = None
    if loop_control_enabled:
        loop_dir = _loop_dir_for(config)
        try:
            control = loop_control.LoopControl(loop_dir, {"risk": "low"})
            _write_loop_config_snapshot(loop_dir, config, config_path)
        except (loop_control.LoopControlError, OSError, ValueError) as exc:
            print(f"loop control error: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            return 2

    model = pick_model(args.model)
    meta = None
    if loop_control_enabled:
        meta = {"autonomy_level": config["autonomy_level"]}
        if control is not None:
            meta["loop_control"] = True
    empty_streak = 0
    n = max((v for v in (_integer(r.get("round")) for r in read_rounds()) if v is not None), default=0)
    done = 0
    review_timeout = getattr(args, "review_timeout", REVIEW_TIMEOUT)
    delay = getattr(args, "delay", 0)
    started = time.monotonic()
    total_tokens = 0
    exit_code = 0
    stop_reason = ""
    should_break = False
    hook_state = {"called": False}

    def finish_round(rec):
        nonlocal empty_streak, total_tokens, exit_code, stop_reason, should_break
        hook_state["called"] = True
        if meta:
            for key, value in meta.items():
                rec.setdefault(key, value)
        if loop_control_enabled:
            rec["decision"] = "retry"
        empty_streak = empty_streak + 1 if rec.get("new_findings") == 0 else 0
        total_tokens += _round_tokens(rec) or 0
        if control is not None:
            try:
                state = _loop_finish_round(control, rec, n, lane)
            except (loop_control.LoopControlError,
                    loop_control.TransitionRefused) as exc:
                print(f"loop control error: {type(exc).__name__}: {exc}",
                      file=sys.stderr)
                exit_code = 2
                stop_reason = "loop_control_error"
                rec["decision"] = "stop"
                rec["stop_reason"] = stop_reason
                should_break = True
                return
            rec["loop_status"] = state["status"]
            rec["loop_reason"] = state["last"]["reason"]
            if state["status"] in loop_control.HALTED_STATES:
                reason = state["last"]["reason"]
                print(f"stopping: loop control {state['status']}: {reason}",
                      flush=True)
                exit_code = 1
                stop_reason = f"loop_control:{state['status']}"
                rec["decision"] = "escalate"
                rec["stop_reason"] = stop_reason
                should_break = True
                return
        # При явном лимите не продолжаем модельные вызовы вслепую.
        # Локальные проверки без модели не требуют счётчиков провайдера.
        if cfg_tokens is not None and lane == "reviewer" and _round_tokens(rec) is None:
            stop_reason = "usage_unknown"
            print("stopping: reviewer usage unknown under max_tokens", flush=True)
            rec["decision"] = "stop"
            rec["stop_reason"] = stop_reason
            exit_code = 1
            should_break = True
            return
        # Полные циклы и пустые раунды считаются от начала запуска,
        # а не от абсолютного номера раунда в журнале.
        if max_empty and done >= len(LANES) and empty_streak >= max_empty:
            if cfg_empty:
                print(f"stopping: max_empty_rounds={cfg_empty} reached "
                      f"({empty_streak} empty rounds after full cycle)",
                      flush=True)
                stop_reason = "max_empty_rounds"
            else:
                print(f"stopping: {empty_streak} empty rounds after full cycle",
                      flush=True)
                stop_reason = "stop_after_empty"
            rec["decision"] = "stop"
            rec["stop_reason"] = stop_reason
            should_break = True
            return
        if cfg_wall is not None:
            elapsed = time.monotonic() - started
            if elapsed >= cfg_wall:
                print(f"stopping: max_wall_seconds reached "
                      f"({elapsed:.3f}s >= {cfg_wall:g}s)", flush=True)
                stop_reason = "max_wall_seconds"
                rec["decision"] = "stop"
                rec["stop_reason"] = stop_reason
                should_break = True
                return
        if cfg_tokens is not None and total_tokens >= cfg_tokens:
            print(f"stopping: max_tokens reached "
                  f"({total_tokens} >= {cfg_tokens})", flush=True)
            stop_reason = "max_tokens"
            rec["decision"] = "stop"
            rec["stop_reason"] = stop_reason
            should_break = True
            return
        if max_rounds is not None and done >= max_rounds:
            if cfg_rounds is not None:
                print(f"stopping: max_rounds reached ({max_rounds})", flush=True)
                stop_reason = "max_rounds"
                rec["decision"] = "stop"
                rec["stop_reason"] = stop_reason
            should_break = True
            return

    while True:
        if STOPFILE.exists():
            print("stop file seen, stopping", flush=True)
            stop_reason = "stop_file"
            break
        if max_rounds is not None and done >= max_rounds:
            if cfg_rounds is not None:
                print(f"stopping: max_rounds reached ({max_rounds})", flush=True)
                stop_reason = "max_rounds"
            break
        if cfg_wall is not None:
            elapsed = time.monotonic() - started
            if elapsed >= cfg_wall:
                print(f"stopping: max_wall_seconds reached "
                      f"({elapsed:.3f}s >= {cfg_wall:g}s)", flush=True)
                stop_reason = "max_wall_seconds"
                break
        if cfg_tokens is not None and total_tokens >= cfg_tokens:
            print(f"stopping: max_tokens reached "
                  f"({total_tokens} >= {cfg_tokens})", flush=True)
            stop_reason = "max_tokens"
            break
        lane = LANES[n % len(LANES)]
        round_no = n + 1
        if control is not None:
            try:
                state = _loop_begin_round(control, round_no, lane)
            except (loop_control.LoopControlError,
                    loop_control.TransitionRefused) as exc:
                print(f"loop control error: {type(exc).__name__}: {exc}",
                      file=sys.stderr)
                exit_code = 2
                stop_reason = "loop_control_error"
                break
            if state["status"] in loop_control.HALTED_STATES:
                reason = state["last"]["reason"]
                print(f"stopping: loop control {state['status']}: {reason}",
                      flush=True)
                exit_code = 1
                stop_reason = f"loop_control:{state['status']}"
                break
        n = round_no
        done += 1
        hook_state["called"] = False
        with _round_meta(meta), _round_hook(
                finish_round if loop_control_enabled else None):
            if review_timeout == REVIEW_TIMEOUT:
                rec = run_one(n, lane, model)
            else:
                rec = run_one(n, lane, model, review_timeout=review_timeout)
        if not hook_state["called"]:
            finish_round(rec)
        if should_break:
            break
        if delay:
            time.sleep(delay)
    if loop_control_enabled and stop_reason:
        heartbeat("stopped", n, "—", os.getpid(), reason=stop_reason)
    else:
        heartbeat("stopped", n, "—", os.getpid())
    render_dashboard()
    return exit_code


def cmd_daemon(args):
    if not _validate_run_options(args):
        return 2
    try:
        _load_loop_config(args)
    except ValueError as exc:
        print(f"loop config error: {exc}", file=sys.stderr)
        return 2
    if PIDFILE.exists():
        pid = None
        try:
            pid = int(PIDFILE.read_text().strip())
        except (OSError, ValueError) as exc:
            print(f"ignoring unreadable pid file: {type(exc).__name__}", file=sys.stderr)
        if pid is not None and pid_alive(pid):
            print("already running", file=sys.stderr)
            return 1
        PIDFILE.unlink(missing_ok=True)
    if STOPFILE.exists():
        STOPFILE.unlink()
    log = LOGFILE.open("ab")
    review_timeout = getattr(args, "review_timeout", REVIEW_TIMEOUT)
    stop_after_empty = getattr(args, "stop_after_empty", 0)
    argv = [sys.executable, str(Path(__file__).resolve()), "run", "--rounds", "0",
            "--model", args.model, "--delay", str(args.delay),
            "--stop-after-empty", str(0 if stop_after_empty is None else stop_after_empty),
            "--review-timeout", str(review_timeout)]
    if getattr(args, "loop_config", None):
        argv += ["--loop-config", str(args.loop_config)]
    if getattr(args, "loop_control", False):
        argv += ["--loop-control"]
    proc = subprocess.Popen(
        argv,
        stdout=log, stderr=log, stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    log.close()
    PIDFILE.write_text(str(proc.pid))
    print(f"perpetual started pid={proc.pid} dashboard={DASHBOARD}")
    return 0


def cmd_stop():
    STOPFILE.parent.mkdir(parents=True, exist_ok=True)
    STOPFILE.write_text("stop\n")
    pid = None
    if PIDFILE.exists():
        try:
            pid = int(PIDFILE.read_text().strip())
        except (OSError, ValueError) as exc:
            print(f"pid file unreadable: {type(exc).__name__}")
    if pid is not None and pid_alive(pid):
        try:
            os.kill(pid, 15)
            print(f"stopped pid={pid}")
        except OSError as exc:
            print(f"stop file written (pid={pid} not terminated: {type(exc).__name__})")
    elif pid is not None:
        print(f"stop file written (pid={pid} is not a live perpetual process; not killed)")
    else:
        print("stop file written (no live pid)")
    PIDFILE.unlink(missing_ok=True)
    heartbeat("stopped", 0, "—", 0)
    render_dashboard()
    return 0


def cmd_status():
    hb = {}
    hb_error = ""
    if HEARTBEAT.exists():
        try:
            raw = HEARTBEAT.read_text(encoding="utf-8")
            print("heartbeat:", raw.strip())
            hb = json.loads(raw)
            if not isinstance(hb, dict):
                raise TypeError("heartbeat is not object")
        except (OSError, TypeError, ValueError) as exc:
            hb_error = type(exc).__name__
            print(f"heartbeat: error={type(exc).__name__}: {str(exc)[:120]}")
            hb = {}
    else:
        print("heartbeat: none")
    if hb:
        hb_errors = []
        state, age, alive, is_live = heartbeat_state(hb, hb_errors)
        if hb_error and hb_error not in hb_errors:
            hb_errors.append(hb_error)
        suffix = f" error={','.join(hb_errors)}" if hb_errors else ""
        print(f"live: state={state} live={is_live} age={age} process_alive={alive}{suffix}")
    else:
        suffix = f" error={hb_error}" if hb_error else ""
        print(f"live: state=unknown live=False age=None process_alive=False{suffix}")
    pid_text = "none"
    try:
        pid_text = PIDFILE.read_text(encoding="utf-8").strip() if PIDFILE.exists() else "none"
    except OSError as exc:
        print(f"pid: error={type(exc).__name__}")
    try:
        pid_value = int(pid_text)
    except ValueError:
        pid_value = None
    print("pid:", pid_text, "(alive=" + str(pid_alive(pid_value)) + ")" if pid_value is not None else "")
    print("rounds:", len(read_rounds()))
    print("dashboard:", DASHBOARD)
    return 0


def _text(value, limit=64):
    if value is None:
        return ""
    return "".join(c for c in str(value) if c.isprintable()).strip()[:limit]


def _integer(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _first(mapping, *keys):
    for key in keys:
        value = mapping.get(key)
        if value not in (None, ""):
            return value
    return None


def _items(data, *keys):
    if isinstance(data, list):
        return [value for value in data if isinstance(value, dict)]
    if not isinstance(data, dict):
        return []
    for key in keys:
        value = data.get(key)
        if isinstance(value, list):
            return [row for row in value if isinstance(row, dict)]
        if isinstance(value, dict):
            rows = []
            for name, row in value.items():
                if isinstance(row, dict):
                    row = dict(row)
                    row.setdefault("id", name)
                    rows.append(row)
            return rows
    if any(key in data for key in ("id", "name", "status", "state", "agent", "task")):
        return [data]
    return []


def _agent_row(item, source):
    name = _first(item, "name", "agent", "id", "sessionId", "session_id", "workerId")
    if isinstance(name, dict):
        name = _first(name, "id", "name")
    role = _first(item, "role", "kind", "type") or source
    status = _first(item, "status", "state") or "unknown"
    model = _first(item, "model", "modelID", "modelId", "model_id")
    if isinstance(model, dict):
        model = _first(model, "id", "name")
    children = None
    for key in ("subagents", "children", "childAgents", "helpers", "subagentCount", "workerCount"):
        if key not in item:
            continue
        value = item[key]
        if isinstance(value, (list, dict)):
            children = len(value)
        else:
            children = _integer(value)
        break
    return {
        "name": _text(name or "?"),
        "role": _text(role),
        "status": _text(status),
        "model": _text(model),
        "children": children,
        "source": source,
    }


def _merge_rows(rows):
    merged = {}
    for row in rows:
        key = (row["name"], row["role"])
        if key not in merged or (merged[key]["children"] is None and row["children"] is not None):
            merged[key] = row
    return list(merged.values())


def _command_argv(argv):
    executable = shutil.which(argv[0])
    if not executable:
        raise FileNotFoundError(argv[0])
    command = [executable, *argv[1:]]
    if executable.lower().endswith((".cmd", ".bat")):
        return ["cmd.exe", "/d", "/s", "/c", *command]  # approval-scan: allow cmd-shell - Windows .cmd shim
    return command


def command_json(argv, timeout=3):
    try:
        proc = subprocess.run(_command_argv(argv), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False, **child_process_kwargs())
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": type(exc).__name__}
    try:
        data = json.loads(proc.stdout)
    except (TypeError, ValueError):
        if proc.returncode:
            return {"ok": False, "error": f"exit_{proc.returncode}"}
        return {"ok": False, "error": "invalid_json"}
    if isinstance(data, dict) and data.get("ok") is False:
        error = data.get("error")
        code = error.get("code") if isinstance(error, dict) else "runtime_error"
        return {"ok": False, "error": _text(code, 40), "data": data}
    if proc.returncode:
        return {"ok": False, "error": f"exit_{proc.returncode}"}
    return {"ok": True, "data": data}


def command_text(argv, timeout=8):
    try:
        proc = subprocess.run(_command_argv(argv), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False, **child_process_kwargs())
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": type(exc).__name__}
    if proc.returncode:
        return {"ok": False, "error": f"exit_{proc.returncode}"}
    return {"ok": True, "text": proc.stdout}


def _jsonl_rows(path):
    if not path.exists():
        return None
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError("jsonl row")
        rows.append(row)
    return rows


def queue_snapshot(state):
    result = {"status": "missing", "claims": 0, "needs_review": 0, "done": 0, "blocked": 0, "other": 0}
    try:
        rows = _jsonl_rows(state / "transcript-claims.jsonl")
    except (OSError, TypeError, ValueError):
        result["status"] = "invalid"
        return result
    if rows is None:
        return result
    result["status"] = "present"
    counts = {}
    for row in rows:
        status = _text(row.get("status"), 20) or "unknown"
        counts[status] = counts.get(status, 0) + 1
    result["claims"] = len(rows)
    result["needs_review"] = counts.get("needs_review", 0)
    result["done"] = counts.get("done", 0)
    result["blocked"] = counts.get("blocked", 0)
    result["other"] = len(rows) - result["needs_review"] - result["done"] - result["blocked"]
    return result


def gate_snapshot(state):
    result = {"status": "missing", "records": 0, "ok": 0, "fail": 0, "last": "—"}
    try:
        rows = _jsonl_rows(state / "task-gate.jsonl")
    except (OSError, TypeError, ValueError):
        result["status"] = "invalid"
        return result
    if rows is None:
        return result
    result["status"] = "present"
    result["records"] = len(rows)
    gates = [_text(row.get("gate"), 10) or "unknown" for row in rows]
    result["ok"] = gates.count("ok")
    result["fail"] = gates.count("fail")
    result["last"] = gates[-1] if gates else "—"
    return result


def checkpoint_snapshot(root=ROOT):
    result = {"status": "missing", "count": 0, "last": "—", "created": "—", "cut": None, "tail": None}
    base = Path(root) / "state" / "checkpoints" / "opencode"
    try:
        if not base.is_dir():
            return result
        dirs = [p for p in base.iterdir() if p.is_dir() and (p / "checkpoint.json").is_file()]
        dirs.sort(key=lambda p: p.stat().st_mtime)
    except OSError:
        result["status"] = "invalid"
        return result
    if not dirs:
        result["status"] = "empty"
        return result
    result.update({"status": "present", "count": len(dirs), "last": _text(dirs[-1].name, 64)})
    try:
        meta = json.loads((dirs[-1] / "checkpoint.json").read_text(encoding="utf-8"))
        if isinstance(meta, dict):
            result["created"] = _text(meta.get("created"), 30) or "—"
            result["cut"] = _integer(meta.get("cut"))
            result["tail"] = _integer(meta.get("tail_messages"))
    except (OSError, TypeError, ValueError):
        result["status"] = "invalid"
    return result


def perpetual_snapshot(root=ROOT):
    root = Path(root)
    local = root / "local"
    state = root / "state" / "tasks" / "perpetual"
    result = {"state": "unknown", "live": False, "rounds": 0, "last": {},
              "queue": queue_snapshot(state), "gate": gate_snapshot(state),
              "checkpoints": checkpoint_snapshot(root)}
    errors = []
    try:
        heartbeat = json.loads((local / "perpetual-heartbeat.json").read_text(encoding="utf-8"))
        if not isinstance(heartbeat, dict):
            raise TypeError("heartbeat row")
    except FileNotFoundError:
        heartbeat = {}
    except (OSError, TypeError, ValueError):
        heartbeat = {}
        errors.append("invalid_heartbeat")
    try:
        rows = [json.loads(line) for line in (state / "perpetual-rounds.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()]
        if not all(isinstance(row, dict) for row in rows):
            raise ValueError("round row")
    except (OSError, TypeError, ValueError):
        rows = []
        errors.append("invalid_rounds")
    result["rounds"] = len(rows)
    if heartbeat:
        heartbeat_errors = []
        state, age, alive, is_live = heartbeat_state(heartbeat, heartbeat_errors)
        errors.extend(heartbeat_errors)
        result.update({
            "state": state,
            "round": _integer(heartbeat.get("round")) if _integer(heartbeat.get("round")) is not None else "—",
            "lane": _text(heartbeat.get("lane"), 20) or "—",
            "pid": _integer(heartbeat.get("pid")),
            "process_alive": alive,
            "age": age,
            "live": is_live,
        })
    if errors:
        result["error"] = ";".join(errors)
    if rows:
        row = rows[-1]
        findings = row.get("findings")
        result["last"] = {
            "round": _integer(row.get("round")) if _integer(row.get("round")) is not None else "—",
            "lane": _text(row.get("lane"), 20) or "—",
            "gate": _text(row.get("gate"), 10) or "—",
            "findings": _integer(row.get("new_findings")) if _integer(row.get("new_findings")) is not None
                        else len(findings) if isinstance(findings, list) else None,
            "model": _text(row.get("model"), 40) or "—",
            "tokens": _round_tokens(row),
        }
    return result


def orca_snapshot(json_runner=command_json):
    result = {"status": "unavailable", "agents": [], "workers": [], "worktrees": None, "error": ""}
    rows = []
    workers = []
    errors = []
    available = False
    specs = (
        (["orca", "worktree", "ps", "--json"], "worktrees"),
        (["orca", "agent", "list", "--json"], "agents"),
        (["orca", "orchestration", "worker-list", "--json"], "workers"),
    )
    for argv, kind in specs:
        response = json_runner(argv)
        if not response.get("ok"):
            errors.append(_text(response.get("error"), 40) or "error")
            continue
        available = True
        data = response.get("data")
        if kind == "worktrees":
            result["worktrees"] = len(_items(data, "worktrees", "items", "data"))
            rows.extend(_agent_row(row, "worktree") for row in _items(data, "agents", "items", "data"))
        elif kind == "agents":
            rows.extend(_agent_row(row, "orca") for row in _items(data, "agents", "items", "data"))
        else:
            workers.extend(_agent_row(row, "worker") for row in _items(data, "workers", "items", "data"))
    result.update({
        "status": "available" if available and not errors else "partial" if available else "unavailable",
        "agents": _merge_rows(rows),
        "workers": _merge_rows(workers),
        "error": ";".join(errors),
    })
    return result


def parse_opencode_agents(text):
    try:
        items = json.loads((text or "").strip() or "[]")
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid agent catalog") from exc
    if not isinstance(items, list):
        raise ValueError("invalid agent catalog")
    rows = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("invalid agent row")
        name = item.get("id") or item.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        rows.append({"name": _text(name, 64), "role": _text(item.get("mode"), 20) or "opencode",
                     "status": "configured", "model": "", "children": None, "source": "opencode"})
    return rows


def opencode_snapshot(text_runner=command_text):
    result = {"status": "unavailable", "agents": [], "live_subagents": None, "error": ""}
    errors = []
    available = False
    agents = text_runner(["opencode", "debug", "agents"])
    if agents.get("ok"):
        try:
            result["agents"] = parse_opencode_agents(agents.get("text", ""))
            available = True
        except ValueError:
            errors.append("invalid_agents")
    else:
        errors.append(_text(agents.get("error"), 40) or "error")
    result.update({
        "status": "configured_only" if available else "unavailable",
        "error": ";".join(errors),
    })
    return result


def parse_sessions(text):
    data = json.loads(text)
    rows = data.get("data") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise ValueError("invalid sessions")
    sessions = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        location = row.get("location") if isinstance(row.get("location"), dict) else {}
        model = row.get("model") if isinstance(row.get("model"), dict) else {}
        tokens = row.get("tokens") if isinstance(row.get("tokens"), dict) else {}
        time_info = row.get("time") if isinstance(row.get("time"), dict) else {}
        cost = row.get("cost")
        sessions.append({
            "id": _text(row.get("id"), 64),
            "parent": _text(row.get("parentID"), 64),
            "directory": _text(location.get("directory"), 120) or "?",
            "agent": _text(row.get("agent"), 30) or "—",
            "model": _text(model.get("id"), 60) or "—",
            "provider": _text(model.get("providerID"), 30) or "—",
            "title": _text(row.get("title"), 120) or "—",
            "outcome": _text(row.get("outcome"), 20) or "unknown",
            "updated": _integer(time_info.get("updated")),
            "tokens": sum(_integer(tokens.get(key)) or 0 for key in ("input", "output", "reasoning")),
            "cost": cost if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None,
        })
    sessions.sort(key=lambda item: item.get("updated") or 0, reverse=True)
    return sessions


def global_sessions_snapshot(text_runner=command_text):
    result = {"status": "unavailable", "sessions": [], "error": ""}
    response = text_runner(["opencode", "api", "get", "/api/session"])
    if not response.get("ok"):
        result["error"] = _text(response.get("error"), 40) or "error"
        return result
    try:
        result["sessions"] = parse_sessions(response.get("text", ""))
    except (TypeError, ValueError):
        result["error"] = "invalid_json"
        return result
    result["status"] = "available"
    return result


def free_model_ids(text):
    pattern = r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+(?::free|-free)(?=\s|$)"
    return sorted(set(re.findall(pattern, text or "")))


def models_snapshot(text_runner=command_text):
    result = {
        "openrouter": {"status": "unavailable", "free_only": True, "paid_calls": 0,
                       "free_models": [], "rate_limit": "unknown", "error": ""},
        "basalt": {"status": "unavailable", "models": [], "error": ""},
    }
    catalog = text_runner(["opencode", "models"])
    if catalog.get("ok"):
        text = catalog.get("text", "")
        result["openrouter"].update({
            "status": "catalog",
            "free_models": [model for model in free_model_ids(text) if model.startswith("openrouter/")],
        })
        result["basalt"].update({
            "status": "catalog",
            "models": sorted(set(re.findall(r"^basalt/[A-Za-z0-9_.-]+$", text, re.M)))[:8],
        })
    else:
        error = _text(catalog.get("error"), 40) or "error"
        result["openrouter"]["error"] = error
        result["basalt"]["error"] = error
    return result


def collect_snapshot(root=ROOT, json_runner=command_json, text_runner=command_text):
    root = Path(root)
    return {
        "ts": now_iso(),
        "root": str(root.resolve()),
        "perpetual": perpetual_snapshot(root),
        "orca": orca_snapshot(json_runner),
        "opencode": opencode_snapshot(text_runner),
        "opencode_sessions": global_sessions_snapshot(text_runner),
        "models": models_snapshot(text_runner),
        "registry": model_registry.registry_snapshot(root),
    }


def _fit(value, width):
    full = "".join(c for c in str(value or "") if c.isprintable()).strip()
    if len(full) > width:
        text = full[:max(0, width - 3)] + "..."
    else:
        text = full
    return text + " " * max(0, width - len(text))


def _unicode_console():
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        "┌─│└┘—".encode(encoding)
        return True
    except (LookupError, UnicodeEncodeError):
        return False


def _panel(title, lines, width, unicode=True):
    inner = max(40, width - 4)
    heading = f" {title} "
    if unicode:
        top = "┌" + heading + "─" * max(0, inner - len(heading)) + "┐"
        body = ["│ " + _fit(line, inner - 2) + " │" for line in lines]
        return [top, *body, "└" + "─" * inner + "┘"]
    top = "+" + heading + "-" * max(0, inner - len(heading)) + "+"
    body = ["| " + _fit(line, inner - 2) + " |" for line in lines]
    return [top, *body, "+" + "-" * inner + "+"]


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _dict_rows(value):
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _agent_lines(rows):
    rows = _dict_rows(rows)
    if not rows:
        return ["no live rows"]
    lines = []
    for row in rows[:8]:
        children = row.get("children") if row.get("children") is not None else "?"
        lines.append(f"{row.get('name', '?')} | {row.get('role', '?')} | {row.get('status', '?')} | "
                     f"model={row.get('model') or '—'} | subagents={children}")
    return lines


def _ordered_models(models):
    models = [model for model in models if isinstance(model, str)]
    preferred = [model for model in models if "glm" in model.lower() or "intellect" in model.lower()]
    return list(dict.fromkeys(preferred + models))


def _age_text(updated):
    if not isinstance(updated, (int, float)) or isinstance(updated, bool):
        return "unknown"
    seconds = max(0, int((time.time() * 1000 - updated) / 1000))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _session_lines(data):
    data = _mapping(data)
    sessions = _dict_rows(data.get("sessions"))
    if not sessions:
        return [f"status={data.get('status', 'unknown')} error={data.get('error') or '—'}"]
    directories = len({_text(row.get("directory"), 120) or "?" for row in sessions})
    agents = {}
    for row in sessions:
        name = _text(row.get("agent"), 30) or "—"
        agents[name] = agents.get(name, 0) + 1
    agent_summary = ", ".join(f"{name}={count}" for name, count in
                               sorted(agents.items(), key=lambda item: (-item[1], item[0]))[:6])
    paid = [row for row in sessions
            if isinstance(row.get("cost"), (int, float)) and not isinstance(row.get("cost"), bool)
            and row["cost"] > 0]
    total_cost = sum(row["cost"] for row in paid)
    lines = [
        f"status={data.get('status', 'unknown')} rows={len(sessions)} dirs={directories} "
        "live=unknown (no status feed)",
        f"agents: {agent_summary or '—'}",
        f"cost: paid_sessions={len(paid)} total=${total_cost:.4f}",
    ]
    if paid:
        lines.append(f"warning: {len(paid)} sessions have non-zero cost (free-only policy)")
    for row in sessions[:6]:
        agent = (_text(row.get("agent"), 30) or "—") + ("(sub)" if row.get("parent") else "")
        cost = row.get("cost")
        cost_text = (f" cost=${cost:.4f}" if isinstance(cost, (int, float))
                      and not isinstance(cost, bool) and cost > 0 else "")
        provider = _text(row.get("provider"), 30) or "—"
        lines.append(f"{_text(row.get('directory'), 120) or '?'} | {agent} | "
                     f"{_text(row.get('model'), 60) or '—'} | "
                     f"{_age_text(row.get('updated'))} | {_text(row.get('title'), 120) or '—'}"
                     f" | provider={provider}{cost_text}")
    return lines


def _catalog_preview(models, prefix, max_len):
    if not models:
        return prefix + "—"
    selected = []
    for model in models:
        candidate = prefix + ", ".join(selected + [model])
        remaining = len(models) - len(selected) - 1
        suffix = f" (+{remaining} more)" if remaining else ""
        if len(candidate) + len(suffix) <= max_len:
            selected.append(model)
        else:
            break
    if not selected:
        available = max(1, max_len - len(prefix) - 3)
        return prefix + models[0][:available] + "..."
    text = prefix + ", ".join(selected)
    remaining = len(models) - len(selected)
    if remaining:
        text += f" (+{remaining} more)"
    return text


def render(snapshot, width=100, color=False, unicode=None):
    snapshot = _mapping(snapshot)
    try:
        width = int(width)
    except (TypeError, ValueError):
        width = 100
    width = max(60, min(width, 160))
    unicode = _unicode_console() if unicode is None else unicode
    lines = [
        "HACHINOSU  //  AGENT BACKGROUND  //  READ-ONLY",
        f"{snapshot.get('ts', '—')}  |  project={snapshot.get('root', '?')}  |  q quit  r refresh",
        "",
    ]
    perpetual = _mapping(snapshot.get("perpetual"))
    last = _mapping(perpetual.get("last"))
    tokens = last.get("tokens")
    queue = _mapping(perpetual.get("queue"))
    gate = _mapping(perpetual.get("gate"))
    checkpoints = _mapping(perpetual.get("checkpoints"))
    lines += _panel("PERPETUAL QUALITY", [
        f"state={perpetual.get('state', 'unknown')} live={perpetual.get('live', False)} "
        f"round={perpetual.get('round', '—')} lane={perpetual.get('lane', '—')}",
        f"rounds={perpetual.get('rounds', 0)} last_gate={last.get('gate', '—')} "
        f"findings={last.get('findings') if last.get('findings') is not None else '—'}",
        f"model={last.get('model', '—')} tokens={tokens if tokens is not None else 'unknown'}",
        f"queue: {queue.get('status', 'unknown')} claims={queue.get('claims', '?')} "
        f"needs_review={queue.get('needs_review', '?')} done={queue.get('done', '?')} "
        f"blocked={queue.get('blocked', '?')}",
        f"task gate: {gate.get('status', 'unknown')} records={gate.get('records', '?')} "
        f"ok={gate.get('ok', '?')} fail={gate.get('fail', '?')} last={gate.get('last', '—')}",
        f"checkpoints: {checkpoints.get('status', 'unknown')} count={checkpoints.get('count', '?')} "
        f"cut={checkpoints.get('cut') if checkpoints.get('cut') is not None else '?'} "
        f"tail={checkpoints.get('tail') if checkpoints.get('tail') is not None else '?'}",
    ], width, unicode)
    orca = _mapping(snapshot.get("orca"))
    orca_agents = _dict_rows(orca.get("agents"))
    orca_workers = _dict_rows(orca.get("workers"))
    orca_rows = orca_agents + orca_workers
    known_children = [row["children"] for row in orca_rows if _integer(row.get("children")) is not None]
    unknown_children = sum(row.get("children") is None for row in orca_rows)
    children = f"{sum(known_children)} known" + (f" / {unknown_children} unknown" if unknown_children else "") if orca_rows else "?"
    orca_lines = [
        f"runtime={orca.get('status', 'unknown')} error={orca.get('error') or '—'}",
        f"agents={len(orca_agents)} workers={len(orca_workers)} "
        f"worktrees={orca.get('worktrees') if orca.get('worktrees') is not None else '?'} subagents={children or '?'}",
        *_agent_lines(orca_rows),
    ]
    lines += [""] + _panel("ORCA / ORCHESTRATION", orca_lines, width, unicode)
    opencode = _mapping(snapshot.get("opencode"))
    opencode_agents = _dict_rows(opencode.get("agents"))
    opencode_lines = [
        f"status={opencode.get('status', 'unknown')} agents={len(opencode_agents)}",
        "live agents/subagents=unknown (no live subagent feed)",
        "configured: " + (", ".join(str(row.get("name", "?")) for row in opencode_agents[:8]) or "—"),
    ]
    lines += [""] + _panel("OPEN CODE", opencode_lines, width, unicode)
    sessions = _mapping(snapshot.get("opencode_sessions"))
    lines += [""] + _panel("OPEN CODE SESSIONS (ALL PROJECTS)", _session_lines(sessions), width, unicode)
    models = _mapping(snapshot.get("models"))
    openrouter = _mapping(models.get("openrouter"))
    basalt = _mapping(models.get("basalt"))
    max_line = max(20, width - 6)
    free_models = [model[len("openrouter/"):] if model.startswith("openrouter/") else model
                    for model in (openrouter.get("free_models") if isinstance(openrouter.get("free_models"), list) else [])
                    if isinstance(model, str)]
    free_line = _catalog_preview(_ordered_models(free_models), "free catalog: ", max_line)
    basalt_models = [model for model in (basalt.get("models") if isinstance(basalt.get("models"), list) else [])
                      if isinstance(model, str)]
    basalt_line = _catalog_preview(basalt_models,
                                   f"Basalt: {basalt.get('status', 'unknown')} models=", max_line)
    registry = _mapping(snapshot.get("registry"))
    loaded_raw = registry.get("basalt_loaded")
    loaded = [item for item in loaded_raw if isinstance(item, str)] if isinstance(loaded_raw, list) else []
    registry_line = (
        f"registry: {registry.get('status', 'unknown')} "
        f"models.dev={registry.get('models_dev_models') if registry.get('models_dev_models') is not None else '?'} "
        f"openrouter_free={registry.get('openrouter_free') if registry.get('openrouter_free') is not None else '?'} "
        f"basalt_loaded={','.join(loaded) or '—'} "
        f"at={registry.get('fetched_at', '—')}"
    )
    model_lines = [
        "OpenRouter: FREE ONLY; paid calls forbidden",
        free_line,
        f"rate limit: {openrouter.get('rate_limit', 'unknown')} (not measured)",
        basalt_line,
        registry_line,
    ]
    lines += [""] + _panel("MODELS / POLICY", model_lines, width, unicode)
    lines += ["", "Read-only: no model calls, no agent launches, no writes."]
    screen = "\n".join(lines)
    if not unicode:
        screen = screen.replace("—", "-").replace("…", "...")
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        screen = screen.encode(encoding, errors="replace").decode(encoding, errors="replace")
    if not color:
        return screen
    colored = []
    for line in screen.splitlines():
        lower = line.lower()
        if any(word in lower for word in ("fail", "unavailable", "error", "blocked")):
            code = 31
        elif any(word in lower for word in ("running", "available", "ok")):
            code = 32
        elif line.startswith("HACHINOSU"):
            code = 36
        else:
            colored.append(line)
            continue
        colored.append(f"\033[{code}m{line}\033[0m")
    return "\n".join(colored)


def wait_console_key(timeout):
    timeout = max(1, min(float(timeout), 60))
    if os.name == "nt":
        import msvcrt
        deadline = time.monotonic() + timeout
        while True:
            if msvcrt.kbhit():
                return msvcrt.getwch().lower()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(0.1, remaining))
    try:
        import select
        ready, _, _ = select.select([sys.stdin], [], [], timeout)
        return sys.stdin.read(1).lower() if ready else None
    except (OSError, ValueError):
        time.sleep(timeout)
        return None


def cmd_console(args):
    if args.json:
        print(json.dumps(collect_snapshot()), flush=True)
        return 0
    if args.once:
        print(render(collect_snapshot(), args.width), flush=True)
        return 0
    if not sys.stdin.isatty():
        print("interactive console requires TTY; use --once", file=sys.stderr)
        return 2
    color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    try:
        while True:
            print("\033[2J\033[H" + render(collect_snapshot(), args.width, color), end="", flush=True)
            key = wait_console_key(args.refresh)
            if key == "q":
                break
    except KeyboardInterrupt:
        print("\nconsole interrupted", file=sys.stderr)
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--rounds", type=int, default=None,
                   help="лимит раундов: 0 = без лимита, не задан = 3 "
                        "(или stop_rules.max_rounds из loop.json)")
    r.add_argument("--model", default="auto")
    r.add_argument("--delay", type=float, default=2.0)
    r.add_argument("--stop-after-empty", type=int, default=None,
                   help="пустых раундов подряд после полного цикла: 0 = никогда, "
                        "не задан = 2 (или stop_rules.max_empty_rounds)")
    r.add_argument("--review-timeout", type=float, default=REVIEW_TIMEOUT,
                   help=f"таймаут запроса reviewer, секунды (по умолчанию {REVIEW_TIMEOUT:g})")
    r.add_argument("--loop-config", "--config", dest="loop_config",
                   default=None, metavar="PATH",
                   help="путь к loop.json (по умолчанию state/tasks/perpetual/loop.json, если есть)")
    r.add_argument("--loop-control", action="store_true",
                   help="включить tools/loop_control.py даже без loop.json")
    r.set_defaults(fn=cmd_run)
    d = sub.add_parser("daemon")
    d.add_argument("--model", default="auto")
    d.add_argument("--delay", type=float, default=2.0)
    d.add_argument("--stop-after-empty", type=int, default=0, help="0 = никогда (до стоп-файла)")
    d.add_argument("--review-timeout", type=float, default=REVIEW_TIMEOUT,
                    help=f"таймаут запроса reviewer, секунды (по умолчанию {REVIEW_TIMEOUT:g})")
    d.add_argument("--loop-config", "--config", dest="loop_config",
                   default=None, metavar="PATH",
                   help="путь к loop.json (передаётся дочернему run)")
    d.add_argument("--loop-control", action="store_true",
                   help="включить tools/loop_control.py в дочернем run")
    d.set_defaults(fn=cmd_daemon)
    sub.add_parser("stop").set_defaults(fn=lambda a: cmd_stop())
    sub.add_parser("status").set_defaults(fn=lambda a: cmd_status())
    sub.add_parser("dashboard").set_defaults(fn=lambda a: (render_dashboard(), 0)[1])
    console = sub.add_parser("console")
    console.add_argument("--once", action="store_true")
    console.add_argument("--json", action="store_true")
    console.add_argument("--refresh", type=float, default=10.0)
    console.add_argument("--width", type=int, default=100)
    console.set_defaults(fn=cmd_console)
    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
