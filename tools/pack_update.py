"""Three-way comparison and reversible installation of a reviewed project pack."""
import hashlib
import json
import os
from pathlib import Path
import re
import uuid

LOCK = ".hachi/lock.json"


def digest(data):
    return None if data is None else hashlib.sha256(data).hexdigest()


def read(path, check):
    check(path)
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def store(path, body, check):
    check(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(body)
        stream.flush()
        os.fsync(stream.fileno())


def allowed_files(check):
    index = Path(__file__).resolve().parents[1] / "templates/skill-pack.json"
    files = json.loads(read(index, check))
    return {(".agents/" if key.startswith("skills/") else ".hachi/") + key
            for key in files if all(re.fullmatch(r"[a-zA-Z0-9._-]+", part) and part not in {".", ".."}
                                    for part in key.split("/"))}


def compare(root, pack, allowed, check):
    old = read(root / LOCK, check)
    lock = json.loads(old or b"null")
    base = lock.get("files") if isinstance(lock, dict) else None
    if not isinstance(base, dict) or ".hachi/VERSION" not in base or not base.keys() <= allowed:
        raise ValueError("missing or unsupported project lock")
    new = json.loads(pack[LOCK])["files"]
    if not new.keys() <= allowed:
        raise ValueError("unsupported pack path")
    report = {name: [] for name in ("add", "change", "obsolete", "conflict")}
    changes = {}
    for name in sorted(base.keys() | new.keys()):
        data = read(root / name, check)
        current = digest(data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")) if data is not None else None
        if current == new.get(name):
            continue
        if current != base.get(name):
            report["conflict"].append(name)
            continue
        action = "obsolete" if name not in new else "change" if name in base else "add"
        report[action].append(name)
        changes[name] = [digest(data), new.get(name)]
    if old != pack[LOCK]:
        changes[LOCK] = [digest(old), digest(pack[LOCK])]
    report["status"] = "conflict" if report["conflict"] else "preview" if changes else "current"
    if report["status"] == "preview":
        report["token"] = digest(json.dumps([str(root), changes, digest(pack[LOCK])]).encode())
    return report, changes


def restore(root, folder, allowed, check):
    changes = json.loads(read(folder / "changes.json", check) or b"null")
    if not isinstance(changes, dict) or not changes or not changes.keys() <= allowed | {LOCK}:
        raise ValueError("invalid or incomplete backup")
    # Check every path before modifying any. Already restored files make crash recovery repeatable.
    restore_files = {}
    for name, pair in changes.items():
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError("invalid backup record")
        before, after = pair
        body = read(folder / "before" / name, check)
        if digest(body) != before:
            raise ValueError("damaged backup: " + name)
        current = digest(read(root / name, check))
        if current == before:
            continue
        if current != after:
            raise ValueError("changed since update: " + name)
        restore_files[name] = (body, current)
    staging = folder / uuid.uuid4().hex
    for name, (body, current) in restore_files.items():
        target = root / name
        temp = staging / name
        check(temp)
        temp.parent.mkdir(parents=True, exist_ok=True)
        if body is not None:
            store(temp, body, check)
        if digest(read(target, check)) != current:
            raise ValueError("concurrent edit: " + name)
        if body is None:
            os.replace(target, temp)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(temp, target)
    return len(restore_files)


def stage(root, folder, changes, pack, check):
    # Stage all bytes before publishing the recovery journal. Commit the lock last.
    for name, (before, after) in changes.items():
        body = read(root / name, check)
        if digest(body) != before:
            raise ValueError("stale plan: " + name)
        if before is not None:
            store(folder / "before" / name, body, check)
        if after is not None:
            if digest(pack[name]) != after:
                raise ValueError("unexpected pack content")
            store(folder / "after" / name, pack[name], check)
    store(folder / "changes.json", json.dumps(changes).encode(), check)


def install(root, folder, changes, allowed, check):
    try:
        for name, (before, after) in changes.items():
            target = root / name
            if digest(read(target, check)) != before:
                raise ValueError("concurrent edit: " + name)
            temp = folder / "after" / name
            check(temp)
            if after is None:
                temp.parent.mkdir(parents=True, exist_ok=True)
                os.replace(target, temp)
            else:
                if digest(read(temp, check)) != after:
                    raise ValueError("damaged staged file: " + name)
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(temp, target)
    except (OSError, ValueError, KeyboardInterrupt):
        restore(root, folder, allowed, check)
        raise


def run(root, command, spec, confirm, check, parse, build):
    if ".." in root.parts:
        raise ValueError("choose a direct project path")
    check(root)
    allowed = allowed_files(check)
    archive = root / "local/hachi-updates"
    pending = archive / "pending"
    check(pending)
    if command == "rollback":
        if confirm or not re.fullmatch(r"pending|[0-9a-f]{32}", spec):
            raise ValueError("expected backup ID or pending")
        if pending.exists() and spec != "pending":
            raise ValueError("recover pending first")
        folder = archive / spec
        restored = restore(root, folder, allowed, check)
        if spec == "pending":
            folder.rename(archive / uuid.uuid4().hex)
        return {"status": "restored", "files": restored}
    if pending.exists():
        raise ValueError("unfinished update, use rollback <dir> pending")
    profile = parse(["auto", spec])
    pack = build(profile)
    report, changes = compare(root, pack, allowed, check)
    report["selection"] = profile
    if not confirm:
        return report
    if report["status"] != "preview" or confirm != ["apply", report["token"]]:
        raise ValueError("conflict or stale plan, preview again")
    backup = uuid.uuid4().hex
    staging = archive / ("stage-" + backup)
    staging.mkdir(parents=True)
    stage(root, staging, changes, pack, check)
    staging.rename(pending)
    try:
        install(root, pending, changes, allowed, check)
    except (OSError, ValueError, KeyboardInterrupt):
        # If rollback itself failed, retain the journal for explicit recovery.
        if all(digest(read(root / k, check)) == pair[0] for k, pair in changes.items()):
            pending.rename(archive / backup)
        raise
    pending.rename(archive / backup)
    return {"status": "applied", "backup": backup, "files": len(changes)}
