"""eval-run.py - прогон eval-кейсов скилла в отдельной рабочей папке.

Временная папка не ограничивает права процесса. Запускайте только доверенный ввод.

По умолчанию dry-run: показывает план. `--run` исполняет кейсы через
`opencode run`, пишет след в state\\traces, запись результата в
evals\\coding-agent\\results и строку в STATS.md. `--judge` добавляет
оценку по рубрике вторым прогоном (модель-судья, не источник истины).

Использование:
    python tools\\eval-run.py handoff
    python tools\\eval-run.py handoff --run --model opencode/subq-savant-1.4-free
    python tools\\eval-run.py handoff --run --model provider/model --judge opencode/qwen3.5-plus --max-cases 1
"""

import argparse
import hashlib
import uuid
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "skills"
RESULTS = ROOT / "evals" / "coding-agent" / "results"
STATS = ROOT / "evals" / "coding-agent" / "STATS.md"
TRACES = ROOT / "state" / "traces"

CASE_RE = re.compile(r"^###\s+Кейс\s+(\d+)\s*:\s*(.+)$")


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


def trace_record(skill, case, model, tokens_in, tokens_out, gate, outcome):
    return {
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


def plain_file(path):
    return path.resolve(strict=True) == path and path.is_file()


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
    return sandbox


def opencode_cmd(*args):
    exe = shutil.which("opencode")
    if not exe:
        return None
    if exe.lower().endswith((".cmd", ".bat")):
        return ["cmd", "/c", exe, *args]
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
        '{"items":[{"item":"<пункт чек-листа>","pass":true}],"verdict":"pass"} '
        "или verdict \"fail\".\n\n"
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
                        pass
                    break


def parse_judge(raw):
    verdicts = [obj for obj in _json_objects(raw) if isinstance(obj, dict) and "verdict" in obj]
    return verdicts[-1] if verdicts else None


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


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("skill")
    ap.add_argument("--model")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--judge", default=None)
    ap.add_argument("--max-cases", type=int, default=3)
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args(argv[1:])

    if args.run and not args.model:
        print("--run requires an explicit --model")
        return 2
    if (not re.fullmatch(r"[\w-]+", args.skill)
            or any(value is not None and not re.fullmatch(r"[\w][\w./:+-]*", value)
                   for value in (args.model, args.judge))
            or min(args.timeout, args.repeat, args.max_cases) < 1):
        print("invalid skill, model or limits")
        return 2
    evals = SKILLS / args.skill / "evals.md"
    if not evals.exists() or not plain_file(evals):
        print("evals.md missing or linked")
        return 2
    cases = parse_cases(evals.read_text(encoding="utf-8", errors="replace"))[: args.max_cases]
    if not cases:
        print("в evals.md не найдено кейсов формата '### Кейс N: ...'")
        return 2
    if any(not c["prompt"] for c in cases):
        print("empty prompt")
        return 2
    print(f"attempts per case: {args.repeat}")
    print(render_plan(args.skill, cases, args.model or "not selected", args.judge, args.run, args.timeout))
    if not args.run:
        return 0

    batch = uuid.uuid4().hex[:12]
    out_dir = RESULTS / datetime.now().strftime("%Y-%m-%d")
    out_dir.mkdir(parents=True, exist_ok=True)
    TRACES.mkdir(parents=True, exist_ok=True)
    trace_file = TRACES / f"{datetime.now().strftime('%Y-%m-%d')}.jsonl"

    ran = ok = rubric_pass = accepted = 0
    seconds = 0.0
    for index, case in enumerate(cases * args.repeat, 1):
        run_id = f"{batch}-{index}"
        sandbox = make_sandbox(args.skill)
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
                if isinstance(candidate, dict) and candidate.get("verdict") in ("pass", "fail"):
                    items = candidate.get("items")
                    if (isinstance(items, list) and len(items) == len(case["expected"])
                            and all(isinstance(item, dict) and type(item.get("pass")) is bool
                                    and item.get("item") == expected
                                    for item, expected in zip(items, case["expected"]))
                            and (candidate["verdict"] == "fail" or all(item["pass"] for item in items))):
                        judge = candidate
                        rubric_pass += judge["verdict"] == "pass"

        seconds += judge_elapsed
        complete = exec_ok and (not args.judge or judge is not None)
        passed = complete and (judge is None or judge["verdict"] == "pass")
        accepted += passed
        gate = ("skip" if judge is None else "ok") if passed else "fail"
        outcome = "done" if passed else ("continue" if complete else "blocked")
        trace = trace_record(args.skill, case, args.model, tokens_in, tokens_out, gate, outcome)
        judge_usage = measured_usage(judge_raw) if judge_exit is not None else (0, 0)
        trace["elapsed_ms"] = round(1000 * (elapsed + judge_elapsed))
        trace["usage_known"] = usage is not None and judge_usage is not None and not (timed_out or judge_to)
        if judge_usage:
            trace["tokens_in"] += judge_usage[0]
            trace["tokens_out"] += judge_usage[1]
        with trace_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(trace, ensure_ascii=False) + "\n")
        record = {
            "gate": gate,
            "outcome": outcome,
            "run_id": run_id,
            "input_sha256": fingerprint,
            "skill": args.skill,
            "case": case["n"],
            "title": case["title"],
            "model": args.model,
            "judge": args.judge,
            "exit": code,
            "timed_out": timed_out,
            "seconds": elapsed,
            "usage_known": usage is not None and not timed_out,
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
        count = f"{trace['tokens_in']}/{trace['tokens_out']}" if trace["usage_known"] else "unknown"
        print(f"  кейс {case['n']}: {gate}/{outcome} · exit {code}{' (timeout)' if timed_out else ''} · {elapsed + judge_elapsed}s · tokens {count}")
    print(f"прогон: {ran} кейсов, прогон ok {ok}, рубрика pass {rubric_pass}, {seconds:.0f}s")
    print("приёмка правки - «не хуже и строго лучше» на одном наборе (skills\\eval-runner)")
    return 0 if accepted == ran else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
