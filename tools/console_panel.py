"""In-terminal controller for the existing Orca pane. No browser or service."""
import os
import difflib
import shutil
import sys
import threading
import time

LABELS = {"checking": "ПРОВЕРКА", "applied": "КОД ПРИМЕНЁН", "draft": "ПАТЧ НА ПРОВЕРКУ", "idle": "ГОТОВ", "running": "ИСПОЛНИТЕЛИ", "review": "РЕВЬЮ",
          "waiting": "ОЖИДАНИЕ", "accepted": "ПРИНЯТО", "rejected": "ОТКЛОНЕНО",
          "stopped": "ОСТАНОВЛЕНО", "blocked": "БЛОК", "rolled_back": "ОТМЕНЕНО"}


def state_label(d):
    if d.get("task") == "swarm" and d.get("state") == "draft":
        return "СОВЕТ ЗАВЕРШЁН"
    return LABELS.get(d.get("state", "idle"), "?")


def _counter(value):
    return type(value) is int and value >= 0


def _usd_text(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return "?"
    return f"{value:.10g}"


def _cache_text(d):
    cache = d.get("cache")
    if isinstance(cache, (tuple, list)) and len(cache) == 2 and all(_counter(v) for v in cache):
        return f"{cache[0]}/{cache[1]}"
    if isinstance(cache, dict) and _counter(cache.get("read")) and _counter(cache.get("write")):
        return f"{cache['read']}/{cache['write']}"
    if isinstance(cache, str) and cache.strip():
        return cache.strip()
    if isinstance(cache, (int, float)) and not isinstance(cache, bool) and cache >= 0:
        return f"{cache:.10g}"
    if "cache_hit_ratio" in d:
        ratio = d["cache_hit_ratio"]
        if isinstance(ratio, (int, float)) and not isinstance(ratio, bool) and 0 <= ratio <= 1:
            return f"{ratio:.10g}"
    read, write = d.get("cache_read_tokens"), d.get("cache_write_tokens")
    if _counter(read) and _counter(write):
        return f"{read}/{write}"
    return "?"


def render(d, history, width, note=""):
    w = max(20, min(width - 1, 78))
    state = state_label(d)
    bar = "-" * w
    usage = "?" if d.get("reserved") and d.get("state") in ("stopped", "blocked") else str(d.get("tokens_in", 0) + d.get("tokens_out", 0))
    cache = _cache_text(d)
    usd = _usd_text(d.get("usd"))
    lines = ["HACHINOSU  /  RSI  /  ORCA", "Qwen4   ·   Basalt   ·   max", bar,
             f"#{d.get('round', 0)}  {state}   {d.get('task', '')}",
             f"Ответы {d.get('callbacks', 0)}/{d.get('expected', 3)}   Токены {usage}",
             f"cache {cache}   usd {usd}",
             "10 ролей → 2 сводки · по 2 запроса" if d.get("task") == "swarm" else "2 исполнителя → ревью → проверка",
             bar, "Последние раунды"]
    for row in history[:4]:
        scores = row.get("scores", {}).get("held_out")
        delta = f"  {scores[0]}→{scores[1]}" if scores else ""
        lines.append(f"{row['round']:>3}  {row['task']}  {state_label(row)}{delta}")
    if d.get("reason"):
        lines.append(d["reason"] + " " + d.get("detail", ""))
    if "cases" in d and d.get("state") != "rolled_back":
        lines.append(f"Тесты {d['baseline']} → {d['cases']}" if d["state"] == "applied" else "Тесты не пройдены")
    lines.extend([bar, "[G] Разработка с тестами", "[R] Раунд     [A] Авто",
                  "[S] Стоп      [B] Откат", "[D] Задача    [V] Итог", "[H] Совет     [Q] Выход",
                  note or ("V · Две сводки и десять ответов" if d.get("task") == "swarm" and d.get("state") == "draft"
                           else "Авто ждёт после 10 раундов")])
    return "\n".join("".join(c for c in str(line) if c.isprintable())[:w] for line in lines)


def preview_patch(api, state):
    if state.get("task") == "swarm":
        if state.get("state") != "draft":
            return "Совет", "Сводка пока недоступна"
        row = api.get(api.BASE / "advice" / (api.change_path(state).name))
        return "Совет", "\n\n".join(row["reviews"] + [
            f"{role} · {answer}" for role, answer in zip(sum(row["roles"], []), row["answers"])])
    if state.get("state") in ("applied", "rolled_back") and state.get("task", "").startswith("fix-"):
        record = api.get(api.change_path(state))
        if record.get("state") == "applied":
            path, raw = api.autoapply.read_target(api.ROOT, record["spec"])
            if api.autoapply.digest(raw) != record["after"]:
                return "Изменено после раунда", "Исходник отличается от проверенного."
            old = bytes.fromhex(record["before"]).decode("utf-8-sig")
            return "Применено", "".join(difflib.unified_diff(
                old.splitlines(True), raw.decode("utf-8-sig").splitlines(True), path.name, path.name, n=1))
        return "Откат", "Изменение отменено."
    latest = max((api.BASE / "drafts").glob("*.json"),
                 key=lambda p: p.stat().st_mtime_ns, default=None)
    return "Черновик", api.get(latest)["patch"] if latest else "Нет сохранённых патчей"


def panel(api):
    if os.name != "nt" or not sys.stdin.isatty():
        raise ValueError("use pipeline run, status or stop from a non-interactive shell")
    import msvcrt
    worker = None
    note = ""
    last = ""
    previous = None
    preview = False
    page = 0
    def execute(auto):
        nonlocal note
        try:
            if isinstance(auto, tuple):
                ok = api.swarm(auto[0], quiet=True)
                note = "V · Сводки и ответы" if ok == 0 else "Совет остановлен"
            elif auto == "develop":
                ok = api.develop(quiet=True)
                note = "Контракты выполнены" if ok == 0 else "Автоприменение остановлено"
            else:
                api.run(10 if auto else 1, auto, quiet=True)
        except (ValueError, KeyError, OSError) as exc:
            note = "Занято или нужен разбор · " + type(exc).__name__

    try:
        while True:
            d = api.get(api.STATUS)
            if not last or d != previous:
                files = sorted((api.ROOT / "state/traces").glob("rsi-*.jsonl"),
                               key=lambda p: p.stat().st_mtime_ns, reverse=True)
                history = []
                for p in files[:4]:
                    try:
                        row = api.get(p)
                        if "state" in row:
                            history.append(row)
                    except (ValueError, OSError):
                        continue
                previous = d
            queued = api.get(api.JOB)
            hint = "В очереди  " + queued["path"] if queued else ""
            screen = render(d, history, shutil.get_terminal_size().columns, note or hint)
            if preview:
                try:
                    title, content = preview_patch(api, d)
                except (KeyError, OSError, ValueError):
                    title, content = "Ошибка", "Невозможно проверить версию файла"
                width, height = shutil.get_terminal_size()
                lines = []
                for line in content.splitlines():
                    clean = "".join(c for c in line if c.isprintable()) or " "
                    chunk = max(10, width - 2)
                    lines.extend(clean[i:i+chunk] for i in range(0, len(clean), chunk))
                size = max(1, height - 4)
                page = max(0, min(page, (len(lines) - 1) // size))
                screen = "\n".join([title + "   [V] Назад   [+/-] Страница", *lines[page*size:(page+1)*size]])
            if screen != last:
                print("\033[2J\033[H" + screen, end="", flush=True)
                last = screen
            if msvcrt.kbhit():
                key = msvcrt.getwch().lower()
                note = ""
                try:
                    if key == "q":
                        break
                    if key == "v":
                        preview, page = not preview, 0
                    elif preview and key != "s":
                        page += int(key == "+") - int(key == "-")
                    elif key == "h" and d.get("state") not in api.ACTIVE and not (worker and worker.is_alive()):
                        goal = input("\nВопрос совету (до 300 символов)  ")
                        if goal.strip():
                            worker = threading.Thread(target=execute, args=((goal,),))
                            worker.start()
                        last = ""
                    elif key == "d" and d.get("state") not in api.ACTIVE:
                        print("\nПример   tools/skills-check.py 30 43")
                        parts = input("Файл и строки  ").split()
                        if len(parts) == 3:
                            api.enqueue(*parts, input("Цель  "))
                        last = ""
                    elif key == "s":
                        note = "Запрошен стоп" if api.stop() == "stopping" else "Нет активного раунда"
                    elif key == "a" and d.get("state") == "waiting":
                        api.resume()
                    elif key == "b":
                        api.rollback()
                    elif key in ("r", "a", "g") and not (worker and worker.is_alive()):
                        worker = threading.Thread(target=execute, args=("develop" if key == "g" else key == "a",))
                        worker.start()
                except (ValueError, KeyError, OSError):
                    note = "Действие недоступно"
            time.sleep(0.25)
    except KeyboardInterrupt:
        pass
    finally:
        if worker and worker.is_alive():
            api.stop()
            worker.join()
        print()
    return 0
