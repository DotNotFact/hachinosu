"""MCP trust registry and tool schema fingerprints (T16).

Local, offline registry of MCP servers and the SHA-256 fingerprints of their
tool schemas. No MCP client, no network and no Code Mode: this tool only
stores trust decisions and compares them with a server manifest.

Registry file: <root>/state/mcp-trust.json (or --lock FILE), schema 1:
  {"schema": 1, "servers": [
    {"name": "demo", "command": "npx", "args": ["-y", "@demo/mcp"],
     "status": "trusted", "schemas": {"search": "<sha256>"},
     "approved_by": "owner", "updated_at": "2026-12-25T00:00:00Z"}
  ]}

A schema fingerprint is SHA-256 over canonical JSON:
  json.dumps(schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
encoded as UTF-8. NaN/Infinity are not valid JSON here.

Commands:
  register <name> --command CMD [--args ...] --schemas FILE [--by WHO]
  verify <manifest.json> [--json]
  block <name>
  revoke <name>
  list [--json]
  status [--json]

register: a new server becomes trusted only with an explicit --by; without it
the server is untrusted. Re-registering with --by is an explicit approval;
without --by blocked/revoked stay blocked/revoked, other servers become
untrusted. Always-allow is forbidden everywhere: any truthy `always_allow`
field in schemas or a manifest is refused.

verify manifest shapes:
  {"server": "demo", "command": "npx", "args": ["-y", "@demo/mcp"],
   "tools": {"search": {"type": "object", "properties": {"q": {"type": "string"}}}}}
  {"name": "demo", "schemas": {"search": {...}}}
  {"server": "demo", "tools": [{"name": "search", "inputSchema": {...}}]}
`command`/`args` are compared when present in the manifest. Unknown server,
non-trusted status, command mismatch, changed/new/missing tool schema and
always_allow all block verification (exit 1).

Strict JSON: duplicate keys and NaN/Infinity are rejected (exit 2). Writes are
atomic (temp file + os.replace).

CLI:
  python tools\\mcp_trust.py register NAME --command CMD [--args ARG ...]
      --schemas FILE [--by WHO] [--root DIR] [--lock FILE]
  python tools\\mcp_trust.py verify MANIFEST [--json] [--root DIR] [--lock FILE]
  python tools\\mcp_trust.py block NAME [--root DIR] [--lock FILE]
  python tools\\mcp_trust.py revoke NAME [--root DIR] [--lock FILE]
  python tools\\mcp_trust.py list [--json] [--root DIR] [--lock FILE]
  python tools\\mcp_trust.py status [--json] [--root DIR] [--lock FILE]

Exit codes: 0 ok, 1 blocked/refused finding, 2 input or JSON/schema error.
"""
import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCK_NAME = Path("state") / "mcp-trust.json"
SCHEMA = 1
STATUSES = ("trusted", "untrusted", "blocked", "revoked")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
HASH_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_TEXT = 1000
MAX_TOOL = 200
MAX_BY = 128
RECORD_FIELDS = {"name", "command", "args", "status", "schemas", "approved_by", "updated_at"}
MANIFEST_KEYS = {"name", "server", "command", "args", "version"}
SCHEMA_HINTS = {
    "type", "properties", "$schema", "required", "items", "enum", "oneOf", "anyOf",
    "allOf", "additionalProperties", "description", "title", "default",
}


class TrustError(ValueError):
    """Invalid registry, manifest, schema or command input (CLI exit 2)."""


class AlwaysAllowError(TrustError):
    """always-allow is forbidden and blocks the action (CLI exit 1)."""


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
        raise TrustError(f"invalid JSON: {exc}") from exc


def _load_json_file(path, what):
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise TrustError(f"cannot read {what} {path}: {type(exc).__name__}: {exc}") from exc
    return strict_json_loads(text)


def assert_no_always_allow(value, where="input"):
    """Raise AlwaysAllowError on any `always_allow` value other than false/null."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "always_allow" and item is not False and item is not None:
                raise AlwaysAllowError(
                    f"always_allow is forbidden ({where}): {item!r}")
            assert_no_always_allow(item, where)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            assert_no_always_allow(item, f"{where}[{index}]")


def canonical_schema_json(schema):
    """Canonical JSON of a tool schema: sorted keys, compact, non-ASCII kept."""
    try:
        return json.dumps(schema, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise TrustError(
            f"schema is not valid JSON: {type(exc).__name__}: {exc}") from exc


def fingerprint_schema(schema):
    """SHA-256 of canonical JSON, UTF-8 encoded, lowercase hex."""
    return hashlib.sha256(canonical_schema_json(schema).encode("utf-8")).hexdigest()


fingerprint = fingerprint_schema


def _fingerprint_value(value):
    """Fingerprint a schema; a 64-hex string is already a fingerprint."""
    if isinstance(value, str) and HASH_RE.fullmatch(value):
        return value
    return fingerprint_schema(value)


def _text(value, label, limit=MAX_TEXT):
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise TrustError(f"invalid {label}")
    return value.strip()


def validate_name(name):
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise TrustError(f"invalid server name: {name!r}")
    return name


def _approver(by):
    if by is None:
        return None
    if not isinstance(by, str) or not by.strip() or len(by.strip()) > MAX_BY:
        raise TrustError("--by must be a non-empty string up to 128 characters")
    return by.strip()


def _tool_name(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > MAX_TOOL
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise TrustError(f"invalid tool name: {value!r}")
    return value.strip()


def _looks_like_schema(value):
    return isinstance(value, dict) and bool(set(value) & SCHEMA_HINTS)


def _unwrap_tools(payload):
    if not isinstance(payload, dict):
        return payload
    keys = set(payload)
    for wrapper in ("tools", "schemas"):
        if wrapper not in payload:
            continue
        value = payload[wrapper]
        if not isinstance(value, (dict, list)):
            continue
        if keys & MANIFEST_KEYS:
            return value
        if keys - {"always_allow"} == {wrapper} and not _looks_like_schema(value):
            return value
    return payload


def extract_tools(payload, label="schemas", check_always=True):
    """Return {tool_name: schema_json_value} from mapping, wrapper or MCP list."""
    if check_always:
        assert_no_always_allow(payload, label)
    tools = _unwrap_tools(payload)
    if isinstance(tools, list):
        result = {}
        for item in tools:
            if not isinstance(item, dict) or "name" not in item:
                raise TrustError(f"invalid tool entry in {label}: name is required")
            tool_name = _tool_name(item["name"])
            if tool_name in result:
                raise TrustError(f"duplicate tool in {label}: {tool_name}")
            schema = None
            for field in ("inputSchema", "input_schema", "schema"):
                if field in item:
                    schema = item[field]
                    break
            if schema is None:
                raise TrustError(f"tool {tool_name!r} has no inputSchema")
            result[tool_name] = schema
        return result
    if not isinstance(tools, dict):
        raise TrustError(f"{label} must be a JSON object or a list of tools")
    result = {}
    for raw_name, value in tools.items():
        if raw_name == "always_allow":
            continue
        tool_name = _tool_name(raw_name)
        if isinstance(value, dict) and any(
                field in value for field in ("inputSchema", "input_schema")):
            schema = value["inputSchema"] if "inputSchema" in value else value["input_schema"]
        else:
            schema = value
        result[tool_name] = schema
    return result


def fingerprint_tools(payload, label="schemas"):
    """Fingerprint every tool schema in a schemas file or manifest."""
    assert_no_always_allow(payload, label)
    tools = extract_tools(payload, label, check_always=False)
    return {name: _fingerprint_value(tools[name]) for name in sorted(tools)}


def _validate_record(raw):
    if not isinstance(raw, dict):
        raise TrustError("server record must be an object")
    unknown = set(raw) - RECORD_FIELDS
    if unknown:
        raise TrustError(f"unknown server record fields: {sorted(unknown)}")
    for field in ("name", "command", "status", "schemas", "updated_at"):
        if field not in raw:
            raise TrustError(f"server record is missing field: {field}")
    name = validate_name(raw["name"])
    command = _text(raw["command"], "command")
    raw_args = raw.get("args", [])
    if not isinstance(raw_args, list):
        raise TrustError(f"{name}: args must be a list")
    args = [_text(item, "arg") for item in raw_args]
    status = raw["status"]
    if not isinstance(status, str) or status not in STATUSES:
        raise TrustError(f"{name}: invalid status: {status!r}")
    raw_schemas = raw["schemas"]
    if not isinstance(raw_schemas, dict):
        raise TrustError(f"{name}: schemas must be an object")
    schemas = {}
    for raw_tool, digest in raw_schemas.items():
        tool_name = _tool_name(raw_tool)
        if not isinstance(digest, str) or not HASH_RE.fullmatch(digest):
            raise TrustError(f"{name}: invalid schema hash for {raw_tool!r}")
        schemas[tool_name] = digest
    approved_by = raw.get("approved_by")
    if approved_by is not None:
        approved_by = _approver(approved_by)
    updated_at = raw["updated_at"]
    if not isinstance(updated_at, str) or not updated_at.strip() or len(updated_at) > 64:
        raise TrustError(f"{name}: invalid updated_at")
    return {
        "name": name,
        "command": command,
        "args": args,
        "status": status,
        "schemas": dict(sorted(schemas.items())),
        "approved_by": approved_by,
        "updated_at": updated_at,
    }


def validate_registry(data):
    if not isinstance(data, dict):
        raise TrustError("registry must be a JSON object")
    if set(data) != {"schema", "servers"}:
        raise TrustError("registry must contain exactly 'schema' and 'servers'")
    if isinstance(data["schema"], bool) or data["schema"] != SCHEMA:
        raise TrustError(f"unsupported schema: {data['schema']!r}")
    if not isinstance(data["servers"], list):
        raise TrustError("servers must be a list")
    records, seen = [], set()
    for raw in data["servers"]:
        record = _validate_record(raw)
        if record["name"] in seen:
            raise TrustError(f"duplicate server: {record['name']}")
        seen.add(record["name"])
        records.append(record)
    records.sort(key=lambda record: record["name"])
    return {"schema": SCHEMA, "servers": records}


def load_registry(lock_path):
    """Load and validate the registry; a missing file is an empty registry."""
    lock_path = Path(lock_path)
    if not lock_path.exists():
        return {"schema": SCHEMA, "servers": []}
    if not lock_path.is_file():
        raise TrustError(f"registry is not a file: {lock_path}")
    try:
        text = lock_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise TrustError(
            f"cannot read registry {lock_path}: {type(exc).__name__}: {exc}") from exc
    return validate_registry(strict_json_loads(text))


def save_registry(lock_path, document):
    """Validate and atomically replace the registry file."""
    document = validate_registry(document)
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = lock_path.with_name(f"{lock_path.name}.tmp-{os.getpid()}")
    payload = json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    try:
        temporary.write_text(payload, encoding="utf-8", newline="\n")
        os.replace(temporary, lock_path)
    finally:
        if temporary.exists():
            temporary.unlink(missing_ok=True)
    return document


def _resolve_lock(root, lock_path):
    root = Path(root)
    return Path(lock_path) if lock_path is not None else root / LOCK_NAME


def register_server(root, lock_path, name, command, schemas, args=None, by=None):
    """Register or update a server, fingerprinting its tool schemas."""
    lock_path = _resolve_lock(root, lock_path)
    name = validate_name(name)
    command = _text(command, "command")
    if args is None:
        args = []
    if not isinstance(args, list):
        raise TrustError("args must be a list")
    clean_args = [_text(item, "arg") for item in args]
    approver = _approver(by)
    if isinstance(schemas, (str, Path)):
        schemas = _load_json_file(schemas, "schemas file")
    fingerprints = fingerprint_tools(schemas, "schemas")
    document = load_registry(lock_path)
    records = {record["name"]: record for record in document["servers"]}
    previous = records.get(name)
    if approver is not None:
        status = "trusted"
    elif previous is not None and previous["status"] in ("blocked", "revoked"):
        status = previous["status"]
    else:
        status = "untrusted"
    record = {
        "name": name,
        "command": command,
        "args": clean_args,
        "status": status,
        "schemas": fingerprints,
        "approved_by": approver if status == "trusted" else None,
        "updated_at": _now(),
    }
    records[name] = record
    save_registry(lock_path, {"schema": SCHEMA, "servers": list(records.values())})
    return {"ok": True, "code": 0, "server": record, "lock": str(lock_path)}


def _finding(rule, server, tool, message, **extra):
    finding = {"rule": rule, "server": server, "tool": tool, "message": message}
    finding.update(extra)
    return finding


def verify_manifest(root, lock_path, manifest):
    """Compare a manifest with the registry; any mismatch blocks (code 1)."""
    lock_path = _resolve_lock(root, lock_path)
    if isinstance(manifest, (str, Path)):
        manifest = _load_json_file(manifest, "manifest")
    always_error = None
    try:
        assert_no_always_allow(manifest, "manifest")
    except AlwaysAllowError as exc:
        always_error = str(exc)
    if not isinstance(manifest, dict):
        raise TrustError("manifest must be a JSON object")
    raw_name = manifest.get("name")
    if raw_name is None:
        raw_name = manifest.get("server")
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise TrustError("manifest must have a non-empty 'name' or 'server'")
    server_name = validate_name(raw_name.strip())
    if not any(key in manifest for key in ("tools", "schemas")):
        raise TrustError("manifest must contain 'tools' or 'schemas'")
    tools = extract_tools(manifest, "manifest", check_always=False)
    actual = {}
    for tool_name in sorted(tools):
        actual[tool_name] = _fingerprint_value(tools[tool_name])
    document = load_registry(lock_path)
    record = next((item for item in document["servers"] if item["name"] == server_name), None)
    findings = []
    if always_error is not None:
        findings.append(_finding("always-allow", server_name, None, always_error))
    if record is None:
        findings.append(_finding(
            "unknown-server", server_name, None, "server is not registered in the trust registry"))
        rows = [{"tool": tool, "registered": None, "actual": actual[tool], "ok": False}
                for tool in sorted(actual)]
        return {"ok": False, "code": 1, "server": server_name, "status": "unknown",
                "findings": findings, "tools": rows, "lock": str(lock_path)}
    if record["status"] != "trusted":
        findings.append(_finding(
            f"{record['status']}-server", server_name, None,
            f"server status is {record['status']}, trust is required"))
    if "command" in manifest:
        manifest_command = _text(manifest["command"], "manifest command")
        manifest_args = manifest.get("args", [])
        if not isinstance(manifest_args, list):
            raise TrustError("manifest args must be a list")
        manifest_args = [_text(item, "manifest arg") for item in manifest_args]
        if manifest_command != record["command"] or manifest_args != record["args"]:
            findings.append(_finding(
                "command-mismatch", server_name, None,
                f"command changed: registered {record['command']!r} {record['args']!r}, "
                f"manifest {manifest_command!r} {manifest_args!r}"))
    registered = record["schemas"]
    rows = []
    for tool in sorted(set(registered) | set(actual)):
        expected = registered.get(tool)
        current = actual.get(tool)
        ok = expected is not None and current is not None and expected == current
        if expected is None:
            findings.append(_finding(
                "unregistered-tool", server_name, tool,
                f"tool is not registered (potential rug pull): {tool}",
                actual=current))
        elif current is None:
            findings.append(_finding(
                "missing-tool", server_name, tool,
                f"registered tool is missing from manifest: {tool}",
                expected=expected))
        elif expected != current:
            findings.append(_finding(
                "schema-changed", server_name, tool,
                f"tool schema changed (rug pull): {tool}",
                expected=expected, actual=current))
        rows.append({"tool": tool, "registered": expected, "actual": current, "ok": ok})
    ok = not findings
    return {"ok": ok, "code": 0 if ok else 1, "server": server_name,
            "status": record["status"], "findings": findings, "tools": rows,
            "lock": str(lock_path)}


def _set_status(root, lock_path, name, status):
    lock_path = _resolve_lock(root, lock_path)
    name = validate_name(name)
    document = load_registry(lock_path)
    record = next((item for item in document["servers"] if item["name"] == name), None)
    if record is None:
        return {"ok": False, "code": 1, "server": None, "lock": str(lock_path),
                "reason": f"unknown server: {name}"}
    record = dict(record)
    record["status"] = status
    record["approved_by"] = None
    record["updated_at"] = _now()
    records = [record if item["name"] == name else item for item in document["servers"]]
    save_registry(lock_path, {"schema": SCHEMA, "servers": records})
    return {"ok": True, "code": 0, "server": record, "lock": str(lock_path)}


def block_server(root, lock_path, name):
    return _set_status(root, lock_path, name, "blocked")


def revoke_server(root, lock_path, name):
    return _set_status(root, lock_path, name, "revoked")


def list_servers(lock_path):
    return load_registry(lock_path)


def status_registry(lock_path):
    lock_path = Path(lock_path)
    exists = lock_path.is_file()
    document = load_registry(lock_path)
    counts = {status: 0 for status in STATUSES}
    for record in document["servers"]:
        counts[record["status"]] += 1
    return {
        "schema": SCHEMA,
        "lock": str(lock_path),
        "exists": exists,
        "servers": len(document["servers"]),
        "counts": counts,
    }


def _add_common(parser, suppress=False):
    default = argparse.SUPPRESS if suppress else None
    parser.add_argument("--root", default=default, help="project root (default: repo root)")
    parser.add_argument("--lock", default=default,
                         help="registry file (default: <root>/state/mcp-trust.json)")


def _resolve_paths(args):
    root = Path(args.root) if getattr(args, "root", None) else ROOT
    lock = Path(args.lock) if getattr(args, "lock", None) else root / LOCK_NAME
    return root, lock


def _configure_streams():
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8")
            except (OSError, ValueError) as exc:
                print(f"mcp-trust: stream reconfigure failed: {type(exc).__name__}: {exc}",
                      file=sys.stderr)


def main(argv=None):
    _configure_streams()
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    _add_common(parser)
    sub = parser.add_subparsers(dest="action", required=True)
    p_register = sub.add_parser("register", help="register a server and fingerprint its schemas")
    p_register.add_argument("name")
    p_register.add_argument("--command", required=True)
    p_register.add_argument("--args", nargs="*", default=[])
    p_register.add_argument("--schemas", required=True)
    p_register.add_argument("--by", default=None)
    _add_common(p_register, suppress=True)
    p_verify = sub.add_parser("verify", help="verify a server manifest against the registry")
    p_verify.add_argument("manifest")
    p_verify.add_argument("--json", action="store_true")
    _add_common(p_verify, suppress=True)
    p_block = sub.add_parser("block", help="mark a server blocked")
    p_block.add_argument("name")
    _add_common(p_block, suppress=True)
    p_revoke = sub.add_parser("revoke", help="mark a server revoked")
    p_revoke.add_argument("name")
    _add_common(p_revoke, suppress=True)
    p_list = sub.add_parser("list", help="list registered servers")
    p_list.add_argument("--json", action="store_true")
    _add_common(p_list, suppress=True)
    p_status = sub.add_parser("status", help="show registry counts and status")
    p_status.add_argument("--json", action="store_true")
    _add_common(p_status, suppress=True)
    args = parser.parse_args(argv)
    root, lock_path = _resolve_paths(args)
    try:
        if args.action == "register":
            result = register_server(root, lock_path, args.name, args.command,
                                      args.schemas, args.args, args.by)
            record = result["server"]
            print(f"registered: {record['name']} status={record['status']} "
                  f"approved_by={record['approved_by'] or '-'} "
                  f"tools={len(record['schemas'])} -> {lock_path}")
            return 0
        if args.action == "verify":
            result = verify_manifest(root, lock_path, args.manifest)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                for finding in result["findings"]:
                    target = finding["tool"] or finding["server"]
                    print(f"BLOCKED: {finding['rule']}: {target}: {finding['message']}")
                state = "ok" if result["ok"] else "blocked"
                print(f"mcp-trust verify: {result['server']} status={result['status']} "
                      f"tools={len(result['tools'])} findings={len(result['findings'])} "
                      f"({state})")
            return result["code"]
        if args.action == "block":
            result = block_server(root, lock_path, args.name)
            if not result["ok"]:
                print(f"FAIL: block refused: {result['reason']}")
                return result["code"]
            print(f"blocked: {result['server']['name']} -> {lock_path}")
            return 0
        if args.action == "revoke":
            result = revoke_server(root, lock_path, args.name)
            if not result["ok"]:
                print(f"FAIL: revoke refused: {result['reason']}")
                return result["code"]
            print(f"revoked: {result['server']['name']} -> {lock_path}")
            return 0
        if args.action == "list":
            document = load_registry(lock_path)
            if args.json:
                print(json.dumps(document, ensure_ascii=False, indent=2))
            else:
                for record in document["servers"]:
                    args_text = " ".join(record["args"]) if record["args"] else "-"
                    print(f"{record['name']}: {record['status']} command={record['command']} "
                          f"args={args_text} tools={len(record['schemas'])} "
                          f"approved_by={record['approved_by'] or '-'} "
                          f"updated_at={record['updated_at']}")
                print(f"mcp-trust list: {len(document['servers'])} servers -> {lock_path}")
            return 0
        result = status_registry(lock_path)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            counts = result["counts"]
            print(f"mcp-trust status: {result['servers']} servers "
                  f"(trusted {counts['trusted']}, untrusted {counts['untrusted']}, "
                  f"blocked {counts['blocked']}, revoked {counts['revoked']}) "
                  f"exists={str(result['exists']).lower()} lock={lock_path}")
        return 0
    except AlwaysAllowError as exc:
        print(f"BLOCKED: always-allow: {exc}")
        return 1
    except TrustError as exc:
        print(f"mcp-trust failed: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print(f"mcp-trust failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
