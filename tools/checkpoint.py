"""checkpoint.py - эталонная реализация контракта состояния (wiki\\long-running.md).

Каталог состояния:
  state.json    последнее зафиксированное состояние {"version", "seq", "data", "ts"}
  journal.jsonl append-only: {"seq", "ts", "op": "commit|pending|release", "data"}
  LOCK          короткий межпроцессный замок на время записи

Гарантии: атомарная запись состояния (tmp + os.replace), fsync журнала до записи
состояния, версия схемы вперёд с миграцией и отказом на чекпойнт из будущего,
pending не меняет зафиксированное.

Использование:
    python tools\\checkpoint.py <каталог> init|show|resume
    python tools\\checkpoint.py <каталог> commit  --json '{"goal":"..."}'
    python tools\\checkpoint.py <каталог> pending --json '{"step":"..."}'
    python tools\\checkpoint.py <каталог> release
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1
STATE = "state.json"
JOURNAL = "journal.jsonl"
LOCK = "LOCK"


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
    def __init__(self, directory):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    @property
    def state_path(self):
        return self.dir / STATE

    @property
    def journal_path(self):
        return self.dir / JOURNAL

    def _write_state(self, obj):
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def init(self):
        with Lock(self.dir / LOCK):
            if not self.state_path.exists():
                self._write_state({"version": SCHEMA_VERSION, "seq": 0, "data": {}, "ts": now()})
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

    def _append(self, op, data, seq):
        line = json.dumps({"seq": seq, "ts": now(), "op": op, "data": data}, ensure_ascii=False)
        with self.journal_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def commit(self, data):
        with Lock(self.dir / LOCK):
            current = self.load()
            seq = int(current.get("seq", 0)) + 1
            self._append("commit", data, seq)
            obj = {"version": SCHEMA_VERSION, "seq": seq, "data": data, "ts": now()}
            self._write_state(obj)
            return obj

    def pending(self, data):
        with Lock(self.dir / LOCK):
            seq = int(self.load().get("seq", 0))
            self._append("pending", data, seq)
            return data

    def release(self):
        with Lock(self.dir / LOCK):
            seq = int(self.load().get("seq", 0))
            self._append("release", None, seq)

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


def migrate(obj):
    obj = dict(obj)
    obj["version"] = SCHEMA_VERSION
    obj.setdefault("seq", 0)
    obj.setdefault("data", {})
    return obj


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir")
    ap.add_argument("command", choices=["init", "show", "resume", "commit", "pending", "release"])
    ap.add_argument("--json", default="{}")
    args = ap.parse_args(argv[1:])
    cp = Checkpoint(args.dir)
    try:
        if args.command == "init":
            print(json.dumps(cp.init(), ensure_ascii=False))
        elif args.command in ("show", "resume"):
            state = cp.load()
            print(json.dumps({"state": state, "pending": cp.open_pending()}, ensure_ascii=False, indent=1))
        elif args.command == "commit":
            print(json.dumps(cp.commit(json.loads(args.json)), ensure_ascii=False))
        elif args.command == "pending":
            cp.pending(json.loads(args.json))
            print("pending записан")
        elif args.command == "release":
            cp.release()
            print("pending снят")
    except (RuntimeError, json.JSONDecodeError) as exc:
        print(f"ошибка: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
