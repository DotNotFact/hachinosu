"""approval-gate.py - эталонная реализация контракта подтверждений (rules\\approvals.md).

Каталог:
  policy.json   {"default": "ask", "rules": [{"action": "...", "decision": "allow|ask|deny"}]}
  events.jsonl  append-only: request / decide / consume

Приоритет: deny > ask > allow (порядок правил не важен).
Fail-closed: нет ответа, неизвестный статус или неизвестный id - не разрешено.
Подтверждение единичное: allowed-once потребляется один раз.

CLI:
  python tools\\approval-gate.py <dir> init
  python tools\\approval-gate.py <dir> request --action delete --target <путь> [--args '{"k":"v"}']
  python tools\\approval-gate.py <dir> decide  --id <id> --status allowed-once|rejected|cancelled|unavailable [--by кто] [--reason почему]
  python tools\\approval-gate.py <dir> check   --id <id>    (0 - разрешено и потреблено; 3 - ждёт; 4 - отказ)
  python tools\\approval-gate.py <dir> list
"""

import argparse
import hashlib
import json
import os
import runpy
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

Lock = runpy.run_path(str(Path(__file__).with_name("checkpoint.py")))["Lock"]

STATUSES = ("allowed-once", "rejected", "cancelled", "unavailable")
POLICY = "policy.json"
EVENTS = "events.jsonl"


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def request_key(action, target, args):
    blob = json.dumps({"action": action, "target": target, "args": args}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def readable_json(data, indent=None):
    """Keep local policies, events and CLI output legible across languages."""
    return json.dumps(data, ensure_ascii=False, indent=indent)


class ApprovalGate:
    def __init__(self, directory):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    def init(self):
        path = self.dir / POLICY
        if not path.exists():
            path.write_text(readable_json({"default": "ask", "rules": []}, indent=1), encoding="utf-8")

    def policy(self):
        path = self.dir / POLICY
        if not path.exists():
            return {"default": "ask", "rules": []}
        return json.loads(path.read_text(encoding="utf-8"))

    def resolve(self, action):
        policy = self.policy()
        decisions = {r.get("decision") for r in policy.get("rules", []) if r.get("action") == action}
        if decisions - {"deny", "ask", "allow"} or policy.get("default", "ask") not in {"deny", "ask", "allow"}:
            return "deny"
        for decision in ("deny", "ask", "allow"):
            if decision in decisions:
                return decision
        return policy.get("default", "ask")

    def _append(self, event):
        with (self.dir / EVENTS).open("a", encoding="utf-8") as fh:
            fh.write(readable_json(event) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def events(self):
        path = self.dir / EVENTS
        if not path.exists():
            return []
        entries = []
        for line in path.read_text(encoding="utf-8").splitlines():
            event = json.loads(line)
            if not isinstance(event, dict) or not event.get("id") or event.get("op") not in ("request", "decide", "consume"):
                raise ValueError("Invalid approval event")
            entries.append(event)
        return entries

    def state(self):
        records = {}
        for event in self.events():
            rid = event.get("id")
            if event.get("op") == "request":
                records[rid] = {
                    "id": rid, "ts": event.get("ts"), "action": event.get("action"),
                    "target": event.get("target"), "args": event.get("args", {}),
                    "status": "pending", "by": None, "reason": None, "consumed": False,
                }
            elif rid in records and event.get("op") == "decide":
                if records[rid]["status"] == "pending" and event.get("status") in STATUSES:
                    records[rid].update(
                        status=event["status"], by=event.get("by"), reason=event.get("reason")
                    )
            elif rid in records and event.get("op") == "consume":
                records[rid]["consumed"] = True
        return records

    def request(self, action, target, args=None):
        with Lock(self.dir / "LOCK"):
            return self._request(action, target, args)

    def _request(self, action, target, args):
        args = args or {}
        key = request_key(action, target, args)
        for record in self.state().values():
            if request_key(record["action"], record["target"], record["args"]) != key:
                continue
            if record["status"] == "pending" or (record["status"] == "allowed-once" and not record["consumed"]):
                return record["id"]
        rid = uuid.uuid4().hex
        self._append({"op": "request", "id": rid, "key": key, "ts": now(),
                      "action": action, "target": target, "args": args})
        return rid

    def decide(self, rid, status, by=None, reason=None):
        with Lock(self.dir / "LOCK"):
            return self._decide(rid, status, by, reason)

    def _decide(self, rid, status, by, reason):
        if status not in STATUSES:
            raise ValueError(f"недопустимый статус: {status}")
        record = self.state().get(rid)
        if not record:
            raise KeyError(f"нет запроса: {rid}")
        if record["status"] != "pending":
            raise RuntimeError(f"уже решено: {record['status']}")
        self._append({"op": "decide", "id": rid, "ts": now(), "status": status, "by": by, "reason": reason})

    def check(self, rid):
        with Lock(self.dir / "LOCK"):
            return self._check(rid)

    def _check(self, rid):
        record = self.state().get(rid)
        if not record or self.resolve(record["action"]) == "deny":
            return 4
        if record["status"] == "allowed-once" and not record["consumed"]:
            self._append({"op": "consume", "id": rid, "ts": now()})
            return 0
        if record["status"] == "pending":
            return 3
        return 4


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir")
    ap.add_argument("command", choices=["init", "request", "decide", "check", "list"])
    ap.add_argument("--action")
    ap.add_argument("--target")
    ap.add_argument("--args", default="{}")
    ap.add_argument("--id")
    ap.add_argument("--status")
    ap.add_argument("--by")
    ap.add_argument("--reason")
    args = ap.parse_args(argv[1:])
    gate = ApprovalGate(args.dir)
    try:
        if args.command == "init":
            gate.init()
            print("политика создана (default ask)")
        elif args.command == "request":
            rid = gate.request(args.action, args.target, json.loads(args.args))
            print(readable_json({"id": rid, "policy": gate.resolve(args.action)}))
        elif args.command == "decide":
            gate.decide(args.id, args.status, args.by, args.reason)
            print("решено")
        elif args.command == "check":
            return gate.check(args.id)
        elif args.command == "list":
            for record in gate.state().values():
                print(readable_json(record))
    except (ValueError, KeyError, RuntimeError, json.JSONDecodeError) as exc:
        print(f"ошибка: {exc}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
