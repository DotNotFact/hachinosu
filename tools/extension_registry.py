"""Extension registry with idempotent disposers (#65).

Registry of local extensions (skills, plugins, MCP servers) and their
lifecycle. The registry owns only its JSON document: it never deletes or
modifies files belonging to an extension. Cleanup is performed by an
explicit callable passed to dispose() (or recorded via status/timestamp when
called from the CLI without a callable).

Registry file: <root>/state/extensions.json (or --registry FILE), schema 1:
  {"schema": 1, "extensions": [
    {"name": "review", "kind": "skill", "version": "1.0.0",
     "origin": "skills/review", "status": "registered",
     "registered_at": "2026-12-25T00:00:00Z", "disposed_at": null}
  ]}

Kinds: skill | plugin | mcp
Statuses: registered | disposed

Rules:
  - Callers provide name, kind, version and origin; status and timestamps are
    assigned by the registry.
  - Re-registering the same name with the identical kind/version/origin is
    idempotent: the existing record is returned unchanged (even after
    disposal). Re-registering the same name with a different declaration is
    refused (exit 1); the old extension must be disposed first.
  - dispose(name, cleanup=None) is idempotent and runs cleanup at most once.
    An unknown name is refused (exit 1) and cleanup is never called. For a
    registered extension the record transitions to "disposed" under the
    registry lock (status + disposed_at saved atomically), then cleanup (if
    provided) runs exactly once OUTSIDE the lock - the callable may call the
    registry (register/dispose) without deadlocking on the file lock. A
    repeated dispose returns code 0 with already_disposed=true and does not
    call cleanup again. If cleanup raises, the transition is rolled back: the
    record stays "registered" and the exception propagates.
  - The JSON document is read and written under checkpoint.Lock and replaced
    atomically (temporary file + fsync + os.replace).
  - Strict JSON: duplicate keys and NaN/Infinity are rejected (exit 2).

CLI:
  python tools\\extension_registry.py register NAME --kind KIND --version V
      --origin ORIGIN [--root DIR] [--registry FILE] [--json]
  python tools\\extension_registry.py register --entry JSON [--root DIR]
      [--registry FILE] [--json]
  python tools\\extension_registry.py list [--json] [--root DIR]
      [--registry FILE]
  python tools\\extension_registry.py dispose NAME [--json] [--root DIR]
      [--registry FILE]

Exit codes: 0 ok (including idempotent repeats), 1 refused (conflict or
unknown extension), 2 input, JSON, registry or cleanup error.
"""
import argparse
import copy
import inspect
import json
import os
import re
import runpy
import sys
from datetime import datetime, timezone
from pathlib import Path

Lock = runpy.run_path(str(Path(__file__).with_name("checkpoint.py")))["Lock"]

ROOT = Path(__file__).resolve().parents[1]
REGISTRY_NAME = Path("state") / "extensions.json"
SCHEMA = 1
KINDS = ("skill", "plugin", "mcp")
STATUSES = ("registered", "disposed")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
ENTRY_FIELDS = ("name", "kind", "version", "origin")
RECORD_FIELDS = ("name", "kind", "version", "origin", "status", "registered_at", "disposed_at")
MAX_VERSION = 64
MAX_ORIGIN = 1000
_BUILTIN_LIST = list


class ExtensionError(ValueError):
    """Invalid registry, entry, schema or command input (CLI exit 2)."""


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key: {key}")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError(f"invalid JSON constant: {value}")


def strict_json_loads(text):
    """Parse JSON rejecting duplicate keys and NaN/Infinity constants."""
    try:
        return json.loads(text, object_pairs_hook=_no_duplicate_keys,
                          parse_constant=_reject_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise ExtensionError(f"invalid JSON: {exc}") from exc


def validate_name(name):
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise ExtensionError(f"invalid extension name: {name!r}")
    return name


def _clean_text(value, label, limit):
    if (not isinstance(value, str) or not value.strip()
            or len(value.strip()) > limit
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ExtensionError(f"invalid {label}")
    return value.strip()


def _valid_timestamp(value):
    if not isinstance(value, str) or not TIMESTAMP_RE.fullmatch(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


def normalize_entry(entry):
    """Validate a caller-provided entry and return its immutable fields."""
    if not isinstance(entry, dict):
        raise ExtensionError("extension entry must be a JSON object")
    unknown = sorted(set(entry) - set(ENTRY_FIELDS))
    if unknown:
        raise ExtensionError(
            f"unknown extension fields: {', '.join(unknown[:10])}")
    missing = [field for field in ENTRY_FIELDS if field not in entry]
    if missing:
        raise ExtensionError(
            f"extension entry is missing fields: {', '.join(missing)}")
    name = validate_name(entry["name"])
    kind = entry["kind"]
    if not isinstance(kind, str) or kind not in KINDS:
        raise ExtensionError(f"invalid kind: {kind!r}")
    version = _clean_text(entry["version"], "version", MAX_VERSION)
    origin = _clean_text(entry["origin"], "origin", MAX_ORIGIN)
    return {"name": name, "kind": kind, "version": version, "origin": origin}


def validate_record(raw):
    if not isinstance(raw, dict):
        raise ExtensionError("extension record must be an object")
    if set(raw) != set(RECORD_FIELDS):
        raise ExtensionError(
            f"extension record must contain exactly: {', '.join(RECORD_FIELDS)}")
    entry = normalize_entry({field: raw[field] for field in ENTRY_FIELDS})
    status = raw["status"]
    if not isinstance(status, str) or status not in STATUSES:
        raise ExtensionError(f"invalid status: {status!r}")
    registered_at = raw["registered_at"]
    if not _valid_timestamp(registered_at):
        raise ExtensionError(f"invalid registered_at: {registered_at!r}")
    disposed_at = raw["disposed_at"]
    if status == "registered":
        if disposed_at is not None:
            raise ExtensionError("registered extension cannot have disposed_at")
    elif not _valid_timestamp(disposed_at):
        raise ExtensionError(f"invalid disposed_at: {disposed_at!r}")
    return {
        "name": entry["name"],
        "kind": entry["kind"],
        "version": entry["version"],
        "origin": entry["origin"],
        "status": status,
        "registered_at": registered_at,
        "disposed_at": disposed_at,
    }


def validate_document(data):
    if not isinstance(data, dict):
        raise ExtensionError("registry must be a JSON object")
    if set(data) != {"schema", "extensions"}:
        raise ExtensionError("registry must contain exactly 'schema' and 'extensions'")
    if isinstance(data["schema"], bool) or data["schema"] != SCHEMA:
        raise ExtensionError(f"unsupported schema: {data['schema']!r}")
    if not isinstance(data["extensions"], _BUILTIN_LIST):
        raise ExtensionError("extensions must be a list")
    records, seen = [], set()
    for raw in data["extensions"]:
        record = validate_record(raw)
        if record["name"] in seen:
            raise ExtensionError(f"duplicate extension: {record['name']}")
        seen.add(record["name"])
        records.append(record)
    records.sort(key=lambda record: record["name"])
    return {"schema": SCHEMA, "extensions": records}


def load_registry(path):
    """Load and validate the registry; a missing file is an empty registry."""
    path = Path(path)
    if not path.exists():
        return {"schema": SCHEMA, "extensions": []}
    if not path.is_file():
        raise ExtensionError(f"registry is not a file: {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ExtensionError(
            f"cannot read registry {path}: {type(exc).__name__}: {exc}") from exc
    return validate_document(strict_json_loads(text))


def save_registry(path, document):
    """Validate and atomically replace the registry file (caller holds Lock)."""
    document = validate_document(document)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    payload = json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink(missing_ok=True)
    return document


def lock_path_for(registry_path):
    registry_path = Path(registry_path)
    return registry_path.with_name(f"{registry_path.name}.lock")


def _invoke_cleanup(cleanup, record):
    try:
        signature = inspect.signature(cleanup)
    except (TypeError, ValueError):
        signature = None
    accepts_record = False
    if signature is not None:
        parameters = signature.parameters.values()
        positional = [
            parameter for parameter in parameters
            if parameter.kind in (parameter.POSITIONAL_ONLY,
                                   parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(
            parameter.kind == parameter.VAR_POSITIONAL
            for parameter in signature.parameters.values())
        accepts_record = bool(positional) or has_varargs
    if accepts_record:
        cleanup(record)
    else:
        cleanup()


class ExtensionRegistry:
    """JSON registry at <root>/state/extensions.json or an explicit path."""

    def __init__(self, root=None, registry_path=None):
        self.root = Path(root) if root is not None else ROOT
        self.path = (Path(registry_path) if registry_path is not None
                      else self.root / REGISTRY_NAME)

    def _lock(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return Lock(lock_path_for(self.path))

    def list(self):
        """Return a sorted copy of all records (registered and disposed)."""
        return copy.deepcopy(load_registry(self.path)["extensions"])

    def register(self, entry):
        clean = normalize_entry(entry)
        with self._lock():
            document = load_registry(self.path)
            existing = next(
                (item for item in document["extensions"] if item["name"] == clean["name"]),
                None)
            if existing is not None:
                same = all(existing[field] == clean[field] for field in ENTRY_FIELDS)
                if not same:
                    return {
                        "ok": False,
                        "code": 1,
                        "extension": copy.deepcopy(existing),
                        "already_registered": False,
                        "reason": (
                            f"extension {clean['name']!r} is already registered as "
                            f"kind={existing['kind']} version={existing['version']} "
                            f"origin={existing['origin']!r}; dispose it first or use a new name"),
                        "registry": str(self.path),
                    }
                return {
                    "ok": True,
                    "code": 0,
                    "extension": copy.deepcopy(existing),
                    "already_registered": True,
                    "registry": str(self.path),
                }
            record = {
                "name": clean["name"],
                "kind": clean["kind"],
                "version": clean["version"],
                "origin": clean["origin"],
                "status": "registered",
                "registered_at": _now(),
                "disposed_at": None,
            }
            document["extensions"].append(record)
            save_registry(self.path, document)
            return {
                "ok": True,
                "code": 0,
                "extension": copy.deepcopy(record),
                "already_registered": False,
                "registry": str(self.path),
            }

    def dispose(self, name, cleanup=None):
        name = validate_name(name)
        if cleanup is not None and not callable(cleanup):
            raise ExtensionError("cleanup must be callable or None")
        with self._lock():
            document = load_registry(self.path)
            record = next(
                (item for item in document["extensions"] if item["name"] == name),
                None)
            if record is None:
                return {
                    "ok": False,
                    "code": 1,
                    "extension": None,
                    "already_disposed": False,
                    "cleanup_ran": False,
                    "reason": f"unknown extension: {name}",
                    "registry": str(self.path),
                }
            if record["status"] == "disposed":
                return {
                    "ok": True,
                    "code": 0,
                    "extension": copy.deepcopy(record),
                    "already_disposed": True,
                    "cleanup_ran": False,
                    "registry": str(self.path),
                }
            cleanup_record = copy.deepcopy(record)
            record["status"] = "disposed"
            record["disposed_at"] = _now()
            save_registry(self.path, document)
            result_record = copy.deepcopy(record)
        # Cleanup вне лока: произвольный код вызывающего не должен исполняться
        # под блокировкой реестра (reentrant register/dispose из cleanup
        # иначе дедлокится на файловом замке). При сбое - откат перехода:
        # запись остаётся "registered", повторный dispose снова выполнит
        # cleanup (контракт модуля и tests test_dispose_cleanup_failure_*).
        if cleanup is not None:
            try:
                _invoke_cleanup(cleanup, cleanup_record)
            except Exception:
                with self._lock():
                    document = load_registry(self.path)
                    stale = next(
                        (item for item in document["extensions"]
                         if item["name"] == name),
                        None)
                    if stale is not None and stale["status"] == "disposed":
                        stale["status"] = "registered"
                        stale["disposed_at"] = None
                        save_registry(self.path, document)
                raise
        return {
            "ok": True,
            "code": 0,
            "extension": result_record,
            "already_disposed": False,
            "cleanup_ran": cleanup is not None,
            "registry": str(self.path),
        }


def register(entry, root=None, registry_path=None):
    """Register an extension; returns a result dict with code 0 or 1."""
    return ExtensionRegistry(root=root, registry_path=registry_path).register(entry)


def list(root=None, registry_path=None):
    """Return a sorted copy of all extension records."""
    return ExtensionRegistry(root=root, registry_path=registry_path).list()


def dispose(name, cleanup=None, root=None, registry_path=None):
    """Idempotently dispose a registered extension; returns a result dict."""
    return ExtensionRegistry(root=root, registry_path=registry_path).dispose(
        name, cleanup=cleanup)


def _add_common(parser, suppress=False):
    default = argparse.SUPPRESS if suppress else None
    parser.add_argument("--root", default=default,
                         help="project root (default: repo root)")
    parser.add_argument("--registry", default=default,
                         help="registry file (default: <root>/state/extensions.json)")


def _resolve_paths(args):
    root = Path(args.root) if getattr(args, "root", None) else ROOT
    registry = (Path(args.registry) if getattr(args, "registry", None)
                else root / REGISTRY_NAME)
    return root, registry


def _configure_streams():
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8")
            except (OSError, ValueError) as exc:
                print(f"extension-registry: stream reconfigure failed: "
                      f"{type(exc).__name__}: {exc}", file=sys.stderr)


def _entry_from_args(args):
    if args.entry is not None:
        entry = strict_json_loads(args.entry)
        if not isinstance(entry, dict):
            raise ExtensionError("--entry must be a JSON object")
        entry = dict(entry)
        if args.name is not None:
            if entry.get("name") not in (None, args.name):
                raise ExtensionError("positional name does not match --entry name")
            entry.setdefault("name", args.name)
        for field, value in (("kind", args.kind), ("version", args.version),
                              ("origin", args.origin)):
            if value is None:
                continue
            if entry.get(field) not in (None, value):
                raise ExtensionError(f"--{field} does not match --entry {field}")
            entry[field] = value
        return entry
    if (args.kind is None and args.version is None and args.origin is None
            and args.name is not None and args.name.lstrip().startswith("{")):
        entry = strict_json_loads(args.name)
        if not isinstance(entry, dict):
            raise ExtensionError("JSON entry must be a JSON object")
        return entry
    if (args.name is None or args.kind is None
            or args.version is None or args.origin is None):
        raise ExtensionError(
            "register requires NAME --kind KIND --version VERSION --origin ORIGIN "
            "or --entry JSON")
    return {
        "name": args.name,
        "kind": args.kind,
        "version": args.version,
        "origin": args.origin,
    }


def main(argv=None):
    _configure_streams()
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    _add_common(parser)
    sub = parser.add_subparsers(dest="action", required=True)

    p_register = sub.add_parser("register", help="register an extension")
    p_register.add_argument("name", nargs="?", help="extension name (or a JSON object)")
    p_register.add_argument("--kind", choices=KINDS, default=None)
    p_register.add_argument("--version", default=None)
    p_register.add_argument("--origin", default=None)
    p_register.add_argument("--entry", default=None,
                             help="JSON object with name, kind, version, origin")
    p_register.add_argument("--json", action="store_true")
    _add_common(p_register, suppress=True)

    p_list = sub.add_parser("list", help="list registered extensions")
    p_list.add_argument("--json", action="store_true")
    _add_common(p_list, suppress=True)

    p_dispose = sub.add_parser("dispose", help="dispose a registered extension")
    p_dispose.add_argument("name")
    p_dispose.add_argument("--json", action="store_true")
    _add_common(p_dispose, suppress=True)

    args = parser.parse_args(argv)
    _root, registry_path = _resolve_paths(args)
    registry = ExtensionRegistry(registry_path=registry_path)
    try:
        if args.action == "register":
            entry = _entry_from_args(args)
            result = registry.register(entry)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            elif result["ok"]:
                record = result["extension"]
                suffix = " (already registered)" if result["already_registered"] else ""
                print(f"registered: {record['name']} kind={record['kind']} "
                      f"version={record['version']} origin={record['origin']} "
                      f"status={record['status']}{suffix} -> {registry.path}")
            else:
                print(f"FAIL: register refused: {result['reason']}")
            return result["code"]
        if args.action == "list":
            extensions = registry.list()
            if args.json:
                print(json.dumps({"schema": SCHEMA, "extensions": extensions},
                                  ensure_ascii=False, indent=2))
            else:
                for record in extensions:
                    print(f"{record['name']}: {record['status']} kind={record['kind']} "
                          f"version={record['version']} origin={record['origin']} "
                          f"registered_at={record['registered_at']} "
                          f"disposed_at={record['disposed_at'] or '-'}")
                print(f"extension-registry list: {len(extensions)} extensions "
                      f"-> {registry.path}")
            return 0
        result = registry.dispose(args.name)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif result["ok"]:
            record = result["extension"]
            suffix = " (already disposed)" if result["already_disposed"] else ""
            print(f"disposed: {record['name']} at {record['disposed_at']}"
                  f"{suffix} -> {registry.path}")
        else:
            print(f"FAIL: dispose refused: {result['reason']}")
        return result["code"]
    except ExtensionError as exc:
        print(f"extension-registry failed: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print(f"extension-registry failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
