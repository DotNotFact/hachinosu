"""checkpoint.py - эталонная реализация контракта состояния (wiki\\long-running.md).

Каталог: state.json {"version", "seq", "data", "ts", "meta"}, append-only
journal.jsonl, LOCK. Гарантии: tmp + os.replace, fsync журнала до state,
миграция схемы вперёд, отказ чекпойнту из будущего, pending не меняет зафиксированное.
Durability: sync (по умолчанию, fsync до возврата), async (очередь + фоновый
writer, flush/close ждут), exit (запись только по flush/close/перед выходом).
Session-tree: fork(session_path, new_path), meta.parent_id/forked_from/lineage.
Tool-loop: pending({"calls": [...]}) + complete_call() + continue_pending().
История: compact_history(keep_last, marker) сжимает state.data["history"], не трогая pending.
CLI: init|show|resume|flush|commit|pending|release|fork --to|continue|complete|compact-history.

"""

import argparse
import copy
import hashlib
import json
import os
import sys
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1
STATE = "state.json"
JOURNAL = "journal.jsonl"
LOCK = "LOCK"

DURABILITY_MODES = ("sync", "async", "exit")
DEFAULT_DURABILITY = "sync"
DEFAULT_HISTORY_KEEP_LAST = 20
DEFAULT_HISTORY_MARKER = "[history truncated]"
TOOL_LOOP_KEYS = ("calls", "tool_calls", "pending_calls")
# Терминальные статусы: и успех, и отказ завершают вызов для continue_pending
# (мёртвый вызов не ретраится). Контракт синхронизирован с wiki\long-running.md
# §Resume незавершённого tool-loop (тест-контракт в tests\test_checkpoint.py).
COMPLETED_TOOL_STATUSES = frozenset(
    {"done", "completed", "finished", "ok", "success",
     "error", "failed", "skipped", "cancelled"})


def validate_durability(value):
    if not isinstance(value, str) or value not in DURABILITY_MODES:
        raise ValueError(
            f"неизвестный режим durability: {value!r}; "
            f"допустимы: {', '.join(DURABILITY_MODES)}")
    return value


def new_session_id():
    return uuid.uuid4().hex


def _legacy_session_id(state):
    # Для состояний без meta (legacy) id выводим из канонического содержимого:
    # детерминирован для одного и того же файла, но не гарантирует стабильность
    # между коммитами — lineage для таких сессий не обещается.
    canonical = json.dumps(state, ensure_ascii=False, sort_keys=True,
                           default=str)
    return "legacy-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Lock:
    def __init__(self, path):
        self.path = path
        self.fh = None

    def __enter__(self):
        # Windows locks byte ranges beyond EOF. Reading the locked byte first
        # raises PermissionError for a second process instead of waiting.
        self.fh = open(self.path, "a+b")
        self.fh.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fh, fcntl.LOCK_EX)
        except OSError:
            self.fh.close()
            raise
        return self

    def __exit__(self, *exc):
        if os.name == "nt":
            import msvcrt
            self.fh.seek(0)
            try:
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        else:
            import fcntl
            fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()


class Checkpoint:
    def __init__(self, directory, durability=None, *, create=True):
        self.dir = Path(directory)
        if create:
            self.dir.mkdir(parents=True, exist_ok=True)
        self.durability = validate_durability(
            DEFAULT_DURABILITY if durability is None else durability)
        self._queue = []
        self._idle = threading.Condition()
        self._worker = None
        self._stop_worker = False
        self._busy = False
        self._worker_error = None
        self._flushed_total = 0
        self._flush_mark = 0
        self._reserved_seq = None

    @property
    def state_path(self):
        return self.dir / STATE

    @property
    def journal_path(self):
        return self.dir / JOURNAL

    def _write_state(self, obj, durable=True):
        tmp = self.state_path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(obj, ensure_ascii=False, indent=1))
            fh.flush()
            if durable:
                os.fsync(fh.fileno())
        os.replace(tmp, self.state_path)

    def _meta_or_legacy(self, state):
        meta = state.get("meta")
        if (isinstance(meta, dict) and isinstance(meta.get("session_id"), str)
                and meta["session_id"]):
            return copy.deepcopy(meta)
        sid = _legacy_session_id(state)
        return {
            "session_id": sid,
            "parent_id": None,
            "forked_from": None,
            "lineage": [sid],
        }

    def session_id(self):
        return self._meta_or_legacy(self.load())["session_id"]

    def init(self):
        with Lock(self.dir / LOCK):
            if not self.state_path.exists():
                sid = new_session_id()
                meta = {
                    "session_id": sid,
                    "parent_id": None,
                    "forked_from": None,
                    "lineage": [sid],
                }
                self._write_state({
                    "version": SCHEMA_VERSION, "seq": 0, "data": {},
                    "ts": now(), "meta": meta,
                })
        return self.load()

    def load(self):
        if not self.state_path.exists():
            return {"version": SCHEMA_VERSION, "seq": 0, "data": {}, "ts": None}
        obj = json.loads(self.state_path.read_text(encoding="utf-8"))
        version = obj.get("version", 0)
        if version > SCHEMA_VERSION:
            raise RuntimeError(f"чекпойнт новее установленной версии: {version} > {SCHEMA_VERSION}")
        if version < SCHEMA_VERSION:
            obj = migrate(obj)
        return obj

    def _apply_batch(self, items):
        with Lock(self.dir / LOCK):
            return self._apply_locked(items)

    def _apply_locked(self, items):
        if not items:
            return None
        current = self.load()
        meta = self._meta_or_legacy(current)
        with self.journal_path.open("a", encoding="utf-8", newline="\n") as fh:
            for item in items:
                fh.write(json.dumps({
                    "seq": item["seq"], "ts": item["ts"],
                    "op": item["op"], "data": item["data"],
                }, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        new_state = None
        for item in items:
            if item["op"] in ("commit", "compact"):
                new_state = {
                    "version": SCHEMA_VERSION, "seq": item["seq"],
                    "data": item["data"], "ts": item["ts"], "meta": meta,
                }
        if new_state is not None:
            self._write_state(new_state, durable=True)
        return new_state

    def _reserve_seq(self, increment=False):
        with self._idle:
            current = int(self.load().get("seq", 0))
            if self._reserved_seq is None:
                self._reserved_seq = current
            self._reserved_seq = max(self._reserved_seq, current)
            if increment:
                self._reserved_seq += 1
            return self._reserved_seq

    def _ensure_worker_locked(self):
        if self._worker is None or not self._worker.is_alive():
            self._stop_worker = False
            self._worker = threading.Thread(
                target=self._worker_loop, name="checkpoint-async", daemon=True)
            self._worker.start()

    def _enqueue(self, item):
        with self._idle:
            self._queue.append(item)
            if self.durability == "async":
                self._ensure_worker_locked()
                self._idle.notify_all()

    def _worker_loop(self):
        while True:
            with self._idle:
                while not self._queue and not self._stop_worker:
                    self._idle.wait()
                if not self._queue and self._stop_worker:
                    return
                batch = self._queue[:]
                del self._queue[:]
                self._busy = True
            try:
                self._apply_batch(batch)
            except Exception as exc:
                with self._idle:
                    self._worker_error = exc
                    self._busy = False
                    self._idle.notify_all()
                continue
            with self._idle:
                self._flushed_total += len(batch)
                self._busy = False
                self._idle.notify_all()

    def has_queued_writes(self):
        with self._idle:
            return bool(self._queue) or self._busy

    def flush(self):
        if self.durability == "sync":
            return 0
        if self.durability == "async":
            with self._idle:
                while self._queue or self._busy:
                    self._idle.wait()
                if self._worker_error is not None:
                    error = self._worker_error
                    self._worker_error = None
                    raise error
                count = self._flushed_total - self._flush_mark
                self._flush_mark = self._flushed_total
                return count
        with self._idle:
            batch = self._queue[:]
            del self._queue[:]
        if not batch:
            return 0
        self._apply_batch(batch)
        return len(batch)

    def close(self):
        count = self.flush()
        if self.durability == "async":
            with self._idle:
                self._stop_worker = True
                self._idle.notify_all()
                worker = self._worker
            if worker is not None and worker is not threading.current_thread():
                worker.join(timeout=5)
                if worker.is_alive():
                    raise RuntimeError("фоновый writer не остановился за отведённое время")
            with self._idle:
                self._worker = None
        return count

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def commit(self, data):
        if self.durability == "sync":
            with Lock(self.dir / LOCK):
                current = self.load()
                seq = int(current.get("seq", 0)) + 1
                item = {"op": "commit", "data": data, "seq": seq, "ts": now()}
                return self._apply_locked([item])
        seq = self._reserve_seq(increment=True)
        ts = now()
        self._enqueue({"op": "commit", "data": data, "seq": seq, "ts": ts})
        meta = self._meta_or_legacy(self.load())
        return {
            "version": SCHEMA_VERSION, "seq": seq, "data": data,
            "ts": ts, "meta": meta,
        }

    def pending(self, data):
        if self.durability == "sync":
            with Lock(self.dir / LOCK):
                seq = int(self.load().get("seq", 0))
                item = {"op": "pending", "data": data, "seq": seq, "ts": now()}
                self._apply_locked([item])
            return data
        seq = self._reserve_seq()
        self._enqueue({"op": "pending", "data": data, "seq": seq, "ts": now()})
        return data

    def release(self):
        if self.durability == "sync":
            with Lock(self.dir / LOCK):
                seq = int(self.load().get("seq", 0))
                item = {"op": "release", "data": None, "seq": seq, "ts": now()}
                self._apply_locked([item])
            return None
        seq = self._reserve_seq()
        self._enqueue({"op": "release", "data": None, "seq": seq, "ts": now()})
        return None

    def complete_call(self, call_id, result=None):
        if not isinstance(call_id, str) or not call_id.strip():
            raise ValueError("call_id должен быть непустой строкой")
        payload = {"call_id": call_id, "result": result}
        if self.durability == "sync":
            with Lock(self.dir / LOCK):
                seq = int(self.load().get("seq", 0))
                item = {"op": "tool_done", "data": payload, "seq": seq, "ts": now()}
                self._apply_locked([item])
            return payload
        seq = self._reserve_seq()
        self._enqueue({"op": "tool_done", "data": payload, "seq": seq, "ts": now()})
        return payload

    def continue_pending(self):
        order = []
        by_id = {}
        completed = set()
        results = {}

        def merge(value):
            calls = _tool_calls(value)
            if calls is None:
                return
            for call in calls:
                call_id = _call_id(call)
                if call_id is None:
                    continue
                if call_id not in by_id:
                    order.append(call_id)
                    by_id[call_id] = copy.deepcopy(call)
                    by_id[call_id].setdefault("id", call_id)
                else:
                    by_id[call_id].update(copy.deepcopy(call))
                if _call_completed(call):
                    completed.add(call_id)
                if "result" in call:
                    results[call_id] = call.get("result")

        merge(self.load().get("data"))
        open_entries = []
        open_done = []
        for entry in self.journal_entries():
            op = entry.get("op")
            if op == "pending":
                open_entries.append(entry.get("data"))
            elif op == "tool_done":
                open_done.append(entry.get("data"))
            elif op in ("commit", "release"):
                open_entries = []
                open_done = []
        for payload in open_entries:
            merge(payload)
        for payload in open_done:
            if not isinstance(payload, dict):
                continue
            call_id = payload.get("call_id")
            if not isinstance(call_id, str) or not call_id:
                continue
            if call_id not in by_id:
                order.append(call_id)
                by_id[call_id] = {"id": call_id}
            completed.add(call_id)
            if "result" in payload:
                results[call_id] = payload.get("result")
        remaining = [copy.deepcopy(by_id[call_id])
                     for call_id in order if call_id not in completed]
        completed_ids = [call_id for call_id in order if call_id in completed]
        return {
            "session_id": self.session_id(),
            "pending": bool(remaining),
            "remaining": remaining,
            "completed": completed_ids,
            "skipped_completed": len(completed_ids),
            "results": results,
        }

    def compact_history(self, keep_last=DEFAULT_HISTORY_KEEP_LAST,
                        marker=DEFAULT_HISTORY_MARKER, key="history"):
        if type(keep_last) is not int or keep_last < 0:
            raise ValueError("keep_last должен быть целым >= 0")
        if not isinstance(marker, str) or not marker:
            raise ValueError("marker должен быть непустой строкой")
        if not isinstance(key, str) or not key:
            raise ValueError("key должен быть непустой строкой")
        self.flush()
        with Lock(self.dir / LOCK):
            current = self.load()
            data = current.get("data")
            if not isinstance(data, dict) or not isinstance(data.get(key), list):
                raise ValueError(f"в state.data нет списка {key}")
            history = data[key]
            if len(history) <= keep_last:
                return current
            dropped = len(history) - keep_last
            kept = copy.deepcopy(history[-keep_last:]) if keep_last else []
            new_data = copy.deepcopy(data)
            new_data[key] = [{"marker": marker, "dropped": dropped}] + kept
            seq = int(current.get("seq", 0)) + 1
            item = {"op": "compact", "data": new_data, "seq": seq, "ts": now()}
            return self._apply_locked([item])

    def journal_entries(self):
        if not self.journal_path.exists():
            return []
        entries = []
        for line in self.journal_path.read_text(encoding="utf-8").splitlines():
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return entries

    def open_pending(self):
        pending = []
        for entry in self.journal_entries():
            if entry.get("op") == "pending":
                pending.append(entry.get("data"))
            elif entry.get("op") in ("commit", "release"):
                pending = []
        return pending

    def fork(self, new_path):
        return fork(self, new_path)


def _tool_calls(value):
    if isinstance(value, dict):
        for key in TOOL_LOOP_KEYS:
            calls = value.get(key)
            if isinstance(calls, list):
                return [call for call in calls if isinstance(call, dict)]
        return None
    if isinstance(value, list):
        calls = [call for call in value
                 if isinstance(call, dict) and _call_id(call) is not None]
        return calls if calls else None
    return None


def _call_id(call):
    for key in ("id", "call_id", "tool_call_id"):
        value = call.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _call_completed(call):
    status = call.get("status")
    if isinstance(status, str) and status.strip().lower() in COMPLETED_TOOL_STATUSES:
        return True
    for key in ("result", "output"):
        if key in call and call[key] is not None:
            return True
    return False


def fork(session_path, new_path):
    """Форкнуть сессию в новый каталог; возвращает состояние потомка.

    `session_path` - экземпляр Checkpoint или путь к каталогу сессии.
    Контракт несохранённых записей: ветка экземпляра проверяет
    has_queued_writes() и отказывает (RuntimeError) - in-memory очередь
    в форк не попадает. Ветка пути форкает только сохранённое состояние:
    in-memory очередь другого живого экземпляра по пути не видна
    (реестра экземпляров нет), поэтому при живом Checkpoint с
    несохранёнными записями используйте метод экземпляра или flush().
    """
    if isinstance(session_path, Checkpoint):
        if session_path.has_queued_writes():
            raise RuntimeError(
                "у исходной сессии есть несохранённые записи; сначала вызовите flush()")
    source_dir = (session_path.dir if isinstance(session_path, Checkpoint)
                   else Path(session_path))
    if not (source_dir / STATE).is_file():
        raise FileNotFoundError(f"сессия не найдена: {source_dir}")
    target_dir = Path(new_path)
    if (os.path.normcase(str(target_dir.resolve()))
            == os.path.normcase(str(source_dir.resolve()))):
        raise ValueError("нельзя форкнуть сессию в тот же каталог")
    if (target_dir / STATE).exists() or (target_dir / JOURNAL).exists():
        raise FileExistsError(f"целевая сессия уже существует: {target_dir}")
    source_cp = Checkpoint(source_dir)
    source_state = source_cp.load()
    parent_meta = source_cp._meta_or_legacy(source_state)
    parent_id = parent_meta["session_id"]
    parent_lineage = parent_meta.get("lineage")
    if not isinstance(parent_lineage, list):
        parent_lineage = []
    parent_lineage = [item for item in parent_lineage if isinstance(item, str)]
    if parent_id not in parent_lineage:
        parent_lineage = parent_lineage + [parent_id]
    child_id = new_session_id()
    child_meta = {
        "session_id": child_id,
        "parent_id": parent_id,
        "forked_from": source_dir.resolve().as_posix(),
        "lineage": parent_lineage + [child_id],
    }
    child_state = copy.deepcopy(source_state)
    child_state["meta"] = child_meta
    target_dir.mkdir(parents=True, exist_ok=True)
    target = Checkpoint(target_dir)
    with Lock(target_dir / LOCK):
        if target.state_path.exists() or target.journal_path.exists():
            raise FileExistsError(f"целевая сессия уже существует: {target_dir}")
        source_journal = source_dir / JOURNAL
        journal_text = (source_journal.read_text(encoding="utf-8")
                         if source_journal.exists() else "")
        if journal_text and not journal_text.endswith("\n"):
            journal_text += "\n"
        fork_entry = json.dumps({
            "seq": int(child_state.get("seq", 0)),
            "ts": now(),
            "op": "fork",
            "data": {"parent_id": parent_id, "forked_from": child_meta["forked_from"]},
        }, ensure_ascii=False) + "\n"
        tmp_journal = target.journal_path.with_suffix(".tmp")
        with tmp_journal.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(journal_text + fork_entry)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_journal, target.journal_path)
        target._write_state(child_state, durable=True)
    return target.load()


def migrate(obj):
    obj = dict(obj)
    obj["version"] = SCHEMA_VERSION
    obj.setdefault("seq", 0)
    obj.setdefault("data", {})
    return obj


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir")
    ap.add_argument("command", choices=[
        "init", "show", "resume", "commit", "pending", "release", "flush",
        "fork", "continue", "complete", "compact-history",
    ])
    ap.add_argument("--json", default="{}")
    ap.add_argument("--durability", choices=DURABILITY_MODES, default=DEFAULT_DURABILITY)
    ap.add_argument("--to", help="каталог новой ветки для fork")
    ap.add_argument("--call-id", help="id завершённого tool call для complete")
    ap.add_argument("--result", default="null")
    ap.add_argument("--keep-last", type=int, default=DEFAULT_HISTORY_KEEP_LAST)
    ap.add_argument("--marker", default=DEFAULT_HISTORY_MARKER)
    ap.add_argument("--history-key", default="history")
    args = ap.parse_args(argv[1:])
    try:
        if args.command == "fork":
            if not args.to:
                raise ValueError("для fork нужен --to <каталог>")
            print(json.dumps(fork(args.dir, args.to), ensure_ascii=False))
            return 0
        cp = Checkpoint(args.dir, durability=args.durability)
        if args.command == "init":
            print(json.dumps(cp.init(), ensure_ascii=False))
        elif args.command in ("show", "resume"):
            state = cp.load()
            print(json.dumps({"state": state, "pending": cp.open_pending()},
                              ensure_ascii=False, indent=1))
        elif args.command == "commit":
            print(json.dumps(cp.commit(json.loads(args.json)), ensure_ascii=False))
        elif args.command == "pending":
            cp.pending(json.loads(args.json))
            print("pending записан")
        elif args.command == "release":
            cp.release()
            print("pending снят")
        elif args.command == "flush":
            print(json.dumps({"flushed": cp.flush(), "durability": cp.durability},
                              ensure_ascii=False))
        elif args.command == "continue":
            print(json.dumps(cp.continue_pending(), ensure_ascii=False, indent=1))
        elif args.command == "complete":
            if not args.call_id:
                raise ValueError("для complete нужен --call-id")
            print(json.dumps(cp.complete_call(args.call_id, json.loads(args.result)),
                              ensure_ascii=False))
        elif args.command == "compact-history":
            print(json.dumps(cp.compact_history(
                args.keep_last, args.marker, args.history_key), ensure_ascii=False))
        cp.close()
    except (RuntimeError, json.JSONDecodeError, ValueError, OSError) as exc:
        print(f"ошибка: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
