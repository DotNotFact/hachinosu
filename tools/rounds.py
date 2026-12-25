"""Wait for existing Orca requests, verify locally, report aggregate evidence."""
import argparse
import concurrent.futures
import json
import os
import re
import runpy
import subprocess
import sys
import time
from statistics import median
from pathlib import Path

from checkpoint import Checkpoint, Lock, now

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "state"
TRACE = STATE / "traces"
TOKEN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}")
check_file = runpy.run_path(str(ROOT / "tools" / "trace-check.py"))["check_file"]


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


def read(path):
    if path.stat().st_size > 65536:
        raise ValueError("input too large")
    obj = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(obj, dict):
        raise ValueError("expected object")
    return obj


def compare(data):
    """Both splits are mandatory. Never promote, tag or merge automatically."""
    improved = False
    for split in ("held_in", "held_out"):
        part = data[split]
        base, cand = part["baseline"], part["candidate"]
        if not isinstance(base, dict) or not isinstance(cand, dict) or not base or base.keys() != cand.keys():
            raise ValueError("expected identical nonempty case sets")
        for key, old in base.items():
            new = cand[key]
            if type(old) is not bool or type(new) is not bool:
                raise ValueError("case scores must be booleans")
            if old and not new:
                return False
            improved |= new and not old
    if data["held_in"]["baseline"].keys() & data["held_out"]["baseline"].keys():
        raise ValueError("overlapping case sets")
    return improved


def validate(job):
    ids = job.get("requests")
    if not isinstance(ids, list) or not 1 <= len(ids) <= 3:
        raise ValueError("expected 1–3 request IDs")
    if not all(isinstance(s, str) and TOKEN.fullmatch(s) for s in [job["task"], *ids]):
        raise ValueError("invalid task or request ID")
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate request ID")
    timeout = job["seconds"]
    if type(timeout) is not int or not 10 <= timeout <= 600:
        raise ValueError("round limit must be 10–600 seconds")
    for field in ("spec_answers", "owner_returns"):
        if field in job and (type(job[field]) is not int or not 0 <= job[field] <= 10000):
            raise ValueError("invalid metric")
    for field in ("skills_loaded", "skills_expected"):
        if field in job and (not isinstance(job[field], list) or not all(
                isinstance(s, str) and TOKEN.fullmatch(s) for s in job[field])):
            raise ValueError("invalid skill observations")


def wait_for(request_id, seconds):
    proc = subprocess.run(["orca", "agent", "wait", request_id, "--timeout", str(seconds), "--json"],
                          capture_output=True, timeout=seconds, check=True)
    try:
        response = json.loads(proc.stdout)
    except (ValueError, TypeError):
        return False
    if not isinstance(response, dict):
        return False
    result = response.get("result")
    if response.get("ok") is not True or not isinstance(result, dict):
        return False
    return (result.get("requestId") == request_id and result.get("status") == "done"
            and result.get("outcome") == "success" and result.get("turn") == "own")


def enabled():
    return subprocess.run(["pwsh", "-NoProfile", "-File", str(ROOT / "tools/hachi.ps1"),
                           "loop", "check"], timeout=8, capture_output=True).returncode == 0


def run_round(job):
    validate(job)
    if not enabled():
        raise ValueError("loop is off")
    cp = Checkpoint(STATE / "rounds")
    with Lock(cp.dir / "conductor.lock"):
        prior = cp.init()
        pending = cp.open_pending()
        if pending and pending != [job]:
            raise ValueError("a different round is pending")
        seen = {rid for entry in cp.journal_entries() if entry.get("op") == "commit"
                for rid in entry["data"]["requests"]}
        if seen.intersection(job["requests"]):
            raise ValueError("already recorded")
        if not pending:
            cp.pending(job)
        started = time.monotonic()
        deadline = started + job["seconds"]
        gate, outcome = "skip", "blocked"
        reason = "worker"
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                tasks = [pool.submit(wait_for, rid, job["seconds"]) for rid in job["requests"]]
                ok = all(f.result() for f in tasks)
            if ok and enabled():
                reason = "verify"
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired("verify", job["seconds"])
                # Verification is a separate subprocess tree. Do not pipe its log to the agent.
                verify = subprocess.run(["pwsh", "-NoProfile", "-File", str(ROOT / "tools/hachi.ps1"), "verify"],
                                        cwd=ROOT, timeout=remaining, stdout=subprocess.DEVNULL)
                gate = "ok" if verify.returncode == 0 else "fail"
                outcome = "done" if gate == "ok" else "blocked"
            elif ok:
                reason = "stopped"
        except subprocess.TimeoutExpired:
            outcome, reason = "budget", "timeout"
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            reason = type(error).__name__
        rec = {"ts": now(), "session": "conductor", "round": prior["seq"] + 1,
               "elapsed_ms": round(1000 * (time.monotonic() - started)),
               "task": job["task"], "model": "external", "gate": gate, "outcome": outcome,
               "reason": reason, "tokens_in": 0, "tokens_out": 0, "usage_known": False}
        for key in ("spec_answers", "owner_returns", "skills_loaded", "skills_expected"):
            if key in job:
                rec[key] = job[key]
        TRACE.mkdir(parents=True, exist_ok=True)
        dst = TRACE / ("round-%08d.jsonl" % rec["round"])
        tmp = dst.with_suffix(".tmp")
        tmp.write_text(json.dumps(rec) + "\n", encoding="utf-8")
        os.replace(tmp, dst)
        cp.commit({"requests": job["requests"], "trace": rec})
        print(f"round {rec['round']} | {outcome} | {reason} | gate {gate}")
        return outcome == "done"


def display_outcome(row):
    if (row["outcome"] == "blocked" and row["gate"] == "skip"
            and row.get("state") == "stopped" and row.get("reason") == "cancelled"):
        return "Остановлено"
    return row["outcome"]


def metrics(rows):
    measured = [r for r in rows if "skills_expected" in r and "skills_loaded" in r]
    hits = sum(len(set(r["skills_expected"]) & set(r["skills_loaded"])) for r in measured)
    loads = sum(len(set(r["skills_loaded"])) for r in measured)
    values = [("Раунды и прогоны", len(rows)), ("Гейт пройден", sum(r["gate"] == "ok" for r in rows)),
              ("Блокировки", sum(display_outcome(r) == "blocked" for r in rows)),
              ("Остановлено по запросу", sum(display_outcome(r) == "Остановлено" for r in rows)),
              ("Лимит исчерпан", sum(r["outcome"] == "budget" for r in rows)),
              ("Точность выбора скиллов", f"{hits}/{loads}" if loads else "—")]
    for field, title in (("spec_answers", "Ответы из спеки"), ("owner_returns", "Возвраты к автору")):
        values.append((title, sum(r[field] for r in rows if field in r) if any(field in r for r in rows) else "—"))
    known = [r for r in rows if r.get("usage_known") is True]
    elapsed = [r["elapsed_ms"] for r in rows if "elapsed_ms" in r]
    values.extend([("Известен расход", f"{len(known)}/{len(rows)}"),
                   ("Измерено токенов", sum(r["tokens_in"] + r["tokens_out"] for r in known) if known else "—"),
                   ("Медиана времени, мс", median(elapsed) if elapsed else "—")])
    return values


def dashboard():
    rows = []
    for path in sorted(TRACE.glob("*.jsonl")):
        if _linked(path) or check_file(path):
            raise ValueError("invalid trace, run trace-check")
        rows.extend(json.loads(s) for s in path.read_text(encoding="utf-8").splitlines() if s.strip())
    cards = "".join(f"<div><dt>{label}</dt><dd>{value}</dd></div>" for label, value in metrics(rows))
    table = "".join(f"<tr><td>{i}</td><td>{r['gate']}</td><td>{display_outcome(r)}</td></tr>"
                    for i, r in enumerate(sorted(rows, key=lambda x:x["ts"], reverse=True)[:12], 1))
    out = ROOT / "local" / "dashboard.html"
    out.parent.mkdir(exist_ok=True)
    # No prompts, paths, identifiers, free text or script in the report.
    out.write_text("""<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Контроль раундов</title>
<style>
:root{color-scheme:light dark;--bg:#f4f6f7;--fg:#102d38;--accent:#006a61;--line:#bdcccf;--card:white}
@media(prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#111c22;--fg:#f0f5f6;--accent:#8cdacb;--line:#34505c;--card:#1b2b35}}
[data-theme=dark]{--bg:#111c22;--fg:#f0f5f6;--accent:#8cdacb;--line:#34505c;--card:#1b2b35}
body{margin:auto;max-width:980px;padding:4vw;color:var(--fg);background:var(--bg);font:16px/1.45 system-ui}
header{color:var(--accent);font:600 13px monospace}h1{font-size:clamp(25px,4vw,40px);margin:12px 0}
dl{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(150px,45%),1fr));gap:10px}
div{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:15px;display:grid;align-content:space-between}
dt{font-size:14px}dd{margin:8px 0 0;font:600 28px monospace;color:var(--accent)}
table{width:100%;border-collapse:collapse;text-align:left}th,td{border-bottom:1px solid var(--line);padding:8px}
</style>""" + f"<header>Hachinosu / {now()}</header><h1>Контроль раундов</h1><dl>{cards}</dl>"
        "<p>Прочерк означает, что измерений нет. Успешный запуск не доказывает качество ответа.</p>"
        "<h2>Последние события</h2>" +
        ("<table><tr><th>№</th><th>Гейт</th><th>Исход</th></tr>" + table + "</table>" if rows else "<p>Событий пока нет.</p>") +
        "</html>", encoding="utf-8")
    print(out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("op", choices=("round", "compare", "dashboard"))
    parser.add_argument("path", nargs="?", type=Path)
    args = parser.parse_args()
    if args.op == "dashboard":
        dashboard()
        return 0
    if args.path is None:
        parser.error("JSON file required")
    job = read(args.path)
    if args.op == "round":
        return 0 if run_round(job) else 1
    passed = compare(job)
    print("eligible for review" if passed else "no promotion")
    return 0 if passed else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, subprocess.SubprocessError) as err:
        print(f"Round stopped ({type(err).__name__}). Check input, tools and pending state.", file=sys.stderr)
        sys.exit(2)
