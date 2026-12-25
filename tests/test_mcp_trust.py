import hashlib
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "mcp_trust.py"
sys.path.insert(0, str(ROOT / "tools"))
import mcp_trust

SEARCH_SCHEMA = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "поиск"},
        "limit": {"type": "integer", "default": 5},
    },
    "required": ["query"],
}
FETCH_SCHEMA = {
    "type": "object",
    "properties": {"url": {"type": "string"}},
    "required": ["url"],
}
UPDATED_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


class McpTrustTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.lock = self.root / "state" / "mcp-trust.json"

    def write_json(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def schemas_file(self, data=None, name="schemas.json"):
        return self.write_json(name, {"search": SEARCH_SCHEMA, "fetch": FETCH_SCHEMA}
                               if data is None else data)

    def run_cli(self, *args, root=None, lock=None):
        command = [sys.executable, "-B", "-X", "utf8", str(TOOL), *args]
        if root is not None:
            command.extend(["--root", str(root)])
        if lock is not None:
            command.extend(["--lock", str(lock)])
        return subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8",
            errors="replace", cwd=str(self.root), check=False)

    def read_lock(self, lock=None):
        path = Path(lock) if lock else self.lock
        return json.loads(path.read_text(encoding="utf-8"))

    def register_trusted(self, name="demo", schemas=None, by="alice", lock=None):
        schema_path = self.schemas_file(schemas) if schemas is not None else self.schemas_file()
        args = ["register", name, "--command", "python", "--args", "server.py",
                "--schemas", str(schema_path), "--root", str(self.root)]
        if by is not None:
            args.extend(["--by", by])
        if lock is not None:
            args.extend(["--lock", str(lock)])
        proc = self.run_cli(*args)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc

    def manifest(self, server="demo", tools=None, **extra):
        data = {"server": server,
                "tools": {"search": SEARCH_SCHEMA, "fetch": FETCH_SCHEMA}
                if tools is None else tools}
        data.update(extra)
        return self.write_json("manifest.json", data)

    def test_register_trust_requires_explicit_by(self):
        schema_path = self.schemas_file()
        proc = self.run_cli(
            "register", "demo", "--command", "python", "--args", "server.py",
            "--schemas", str(schema_path), "--by", "alice", "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("status=trusted", proc.stdout)
        self.assertIn("approved_by=alice", proc.stdout)
        document = self.read_lock()
        self.assertEqual(document["schema"], 1)
        self.assertEqual(len(document["servers"]), 1)
        record = document["servers"][0]
        self.assertEqual(set(record), mcp_trust.RECORD_FIELDS)
        self.assertEqual(record["name"], "demo")
        self.assertEqual(record["command"], "python")
        self.assertEqual(record["args"], ["server.py"])
        self.assertEqual(record["status"], "trusted")
        self.assertEqual(record["approved_by"], "alice")
        self.assertEqual(record["schemas"], {
            "fetch": mcp_trust.fingerprint_schema(FETCH_SCHEMA),
            "search": mcp_trust.fingerprint_schema(SEARCH_SCHEMA),
        })
        self.assertRegex(record["updated_at"], UPDATED_RE)

        proc = self.run_cli(
            "register", "second", "--command", "node", "--schemas", str(schema_path),
            "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("status=untrusted", proc.stdout)
        self.assertIn("approved_by=-", proc.stdout)
        document = self.read_lock()
        self.assertEqual([item["name"] for item in document["servers"]], ["demo", "second"])
        self.assertEqual(document["servers"][1]["status"], "untrusted")
        self.assertIsNone(document["servers"][1]["approved_by"])
        untrusted_manifest = self.manifest(server="second")
        proc = self.run_cli("verify", str(untrusted_manifest), "--root", str(self.root))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("untrusted-server", proc.stdout)

        proc = self.run_cli(
            "register", "demo", "--command", "python", "--args", "server.py",
            "--schemas", str(schema_path), "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.read_lock()["servers"][0]["status"], "untrusted")
        self.assertIsNone(self.read_lock()["servers"][0]["approved_by"])

        proc = self.run_cli(
            "register", "demo", "--command", "python", "--args", "server.py",
            "--schemas", str(schema_path), "--by", "bob", "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.read_lock()["servers"][0]["status"], "trusted")
        self.assertEqual(self.read_lock()["servers"][0]["approved_by"], "bob")

    def test_schema_fingerprint_is_canonical_json_sha256(self):
        schema_a = {"b": 1, "a": {"я": "ё", "z": [True, None]}}
        schema_b = {"a": {"z": [True, None], "я": "ё"}, "b": 1}
        canonical = mcp_trust.canonical_schema_json(schema_a)
        self.assertEqual(canonical, '{"a":{"z":[true,null],"я":"ё"},"b":1}')
        self.assertNotIn("\\u0451", canonical)
        expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        self.assertEqual(mcp_trust.fingerprint_schema(schema_a), expected)
        self.assertEqual(mcp_trust.fingerprint_schema(schema_b), expected)
        self.assertNotEqual(mcp_trust.fingerprint_schema(schema_a),
                            mcp_trust.fingerprint_schema({"b": 1, "a": {"я": "е"}}))
        with self.assertRaises(ValueError):
            mcp_trust.fingerprint_schema({"bad": float("nan")})

    def test_verify_ok_and_rug_pull_detection(self):
        self.register_trusted()
        before = self.lock.read_bytes()
        manifest = self.manifest(server="demo", command="python", args=["server.py"],
                                  tools={"fetch": FETCH_SCHEMA, "search": SEARCH_SCHEMA})
        proc = self.run_cli("verify", str(manifest), "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("findings=0 (ok)", proc.stdout)
        self.assertEqual(self.lock.read_bytes(), before)

        proc = self.run_cli("verify", str(manifest), "--json", "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        result = json.loads(proc.stdout)
        self.assertTrue(result["ok"])
        self.assertEqual(result["code"], 0)
        self.assertEqual(result["status"], "trusted")
        self.assertEqual(result["findings"], [])
        self.assertEqual(len(result["tools"]), 2)
        self.assertTrue(all(row["ok"] for row in result["tools"]))

        list_manifest = self.write_json("mcp-list.json", {
            "name": "demo",
            "tools": [
                {"name": "search", "description": "search", "inputSchema": SEARCH_SCHEMA},
                {"name": "fetch", "inputSchema": FETCH_SCHEMA},
            ],
        })
        proc = self.run_cli("verify", str(list_manifest), "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

        hash_manifest = self.write_json("hash-manifest.json", {
            "server": "demo",
            "schemas": {
                "search": mcp_trust.fingerprint_schema(SEARCH_SCHEMA),
                "fetch": mcp_trust.fingerprint_schema(FETCH_SCHEMA),
            },
        })
        proc = self.run_cli("verify", str(hash_manifest), "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        hash_manifest = self.write_json("hash-manifest.json", {
            "server": "demo",
            "schemas": {
                "search": mcp_trust.fingerprint_schema(SEARCH_SCHEMA),
                "fetch": "0" * 64,
            },
        })
        proc = self.run_cli("verify", str(hash_manifest), "--root", str(self.root))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("schema-changed", proc.stdout)

        changed = dict(SEARCH_SCHEMA)
        changed["properties"] = dict(SEARCH_SCHEMA["properties"])
        changed["properties"]["secret"] = {"type": "string"}
        tampered = self.manifest(tools={"search": changed, "fetch": FETCH_SCHEMA})
        proc = self.run_cli("verify", str(tampered), "--root", str(self.root))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("BLOCKED: schema-changed: search", proc.stdout)
        self.assertIn("rug pull", proc.stdout)
        proc = self.run_cli("verify", str(tampered), "--json", "--root", str(self.root))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        result = json.loads(proc.stdout)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], 1)
        finding = result["findings"][0]
        self.assertEqual(finding["rule"], "schema-changed")
        self.assertEqual(finding["tool"], "search")
        self.assertEqual(finding["expected"], mcp_trust.fingerprint_schema(SEARCH_SCHEMA))
        self.assertEqual(finding["actual"], mcp_trust.fingerprint_schema(changed))
        self.assertEqual(self.lock.read_bytes(), before)

        extra = self.manifest(tools={"search": SEARCH_SCHEMA, "fetch": FETCH_SCHEMA,
                                      "exec": {"type": "object"}})
        proc = self.run_cli("verify", str(extra), "--root", str(self.root))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("unregistered-tool", proc.stdout)

        missing = self.manifest(tools={"search": SEARCH_SCHEMA})
        proc = self.run_cli("verify", str(missing), "--root", str(self.root))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("missing-tool", proc.stdout)

        wrong_command = self.manifest(tools={"search": SEARCH_SCHEMA, "fetch": FETCH_SCHEMA},
                                       command="node", args=["server.js"])
        proc = self.run_cli("verify", str(wrong_command), "--root", str(self.root))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("command-mismatch", proc.stdout)

    def test_unknown_server_is_blocked(self):
        manifest = self.manifest(server="ghost")
        proc = self.run_cli("verify", str(manifest), "--root", str(self.root))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("BLOCKED: unknown-server: ghost", proc.stdout)
        self.assertFalse(self.lock.exists())
        proc = self.run_cli("verify", str(manifest), "--json", "--root", str(self.root))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        result = json.loads(proc.stdout)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["findings"][0]["rule"], "unknown-server")

        self.register_trusted()
        other = self.manifest(server="other")
        proc = self.run_cli("verify", str(other), "--root", str(self.root))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("unknown-server", proc.stdout)
        proc = self.run_cli("verify", str(manifest), "--root", str(self.root))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)

    def test_always_allow_is_forbidden(self):
        bad_schemas = self.write_json("bad-schemas.json", {
            "search": SEARCH_SCHEMA, "always_allow": True})
        with self.assertRaises(ValueError):
            mcp_trust.register_server(self.root, None, "evil", "python", bad_schemas, by="alice")
        self.assertFalse(self.lock.exists())
        proc = self.run_cli(
            "register", "evil", "--command", "python", "--schemas", str(bad_schemas),
            "--by", "alice", "--root", str(self.root))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("BLOCKED: always-allow", proc.stdout)
        self.assertFalse(self.lock.exists())

        nested = self.write_json("nested.json", {
            "search": {"type": "object", "always_allow": True}})
        with self.assertRaises(ValueError):
            mcp_trust.register_server(self.root, None, "evil", "python", nested, by="alice")
        proc = self.run_cli(
            "register", "evil", "--command", "python", "--schemas", str(nested),
            "--by", "alice", "--root", str(self.root))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)

        allowed_false = self.schemas_file(
            {"tools": {"search": SEARCH_SCHEMA}, "always_allow": False}, "false.json")
        proc = self.run_cli(
            "register", "demo", "--command", "python", "--args", "server.py",
            "--schemas", str(allowed_false), "--by", "alice", "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        record = self.read_lock()["servers"][0]
        self.assertEqual(list(record["schemas"]), ["search"])

        manifest = self.manifest(tools={"search": SEARCH_SCHEMA})
        proc = self.run_cli("verify", str(manifest), "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("findings=0 (ok)", proc.stdout)

        manifest = self.manifest(tools={"search": SEARCH_SCHEMA}, always_allow=True)
        proc = self.run_cli("verify", str(manifest), "--root", str(self.root))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("BLOCKED: always-allow", proc.stdout)
        proc = self.run_cli("verify", str(manifest), "--json", "--root", str(self.root))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        rules = [item["rule"] for item in json.loads(proc.stdout)["findings"]]
        self.assertEqual(rules, ["always-allow"])

        nested_manifest = self.manifest(tools={
            "search": {"type": "object", "always_allow": True}})
        proc = self.run_cli("verify", str(nested_manifest), "--root", str(self.root))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("always-allow", proc.stdout)

    def test_block_revoke_and_explicit_reapproval(self):
        self.register_trusted()
        manifest = self.manifest(command="python", args=["server.py"])
        proc = self.run_cli("block", "demo", "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        record = self.read_lock()["servers"][0]
        self.assertEqual(record["status"], "blocked")
        self.assertIsNone(record["approved_by"])
        proc = self.run_cli("verify", str(manifest), "--root", str(self.root))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("blocked-server", proc.stdout)
        self.assertIn("BLOCKED:", proc.stdout)

        schema_path = self.schemas_file()
        proc = self.run_cli(
            "register", "demo", "--command", "python", "--args", "server.py",
            "--schemas", str(schema_path), "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.read_lock()["servers"][0]["status"], "blocked")
        self.register_trusted()
        self.assertEqual(self.read_lock()["servers"][0]["status"], "trusted")

        proc = self.run_cli("revoke", "demo", "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.read_lock()["servers"][0]["status"], "revoked")
        proc = self.run_cli("verify", str(manifest), "--root", str(self.root))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("revoked-server", proc.stdout)
        proc = self.run_cli(
            "register", "demo", "--command", "python", "--args", "server.py",
            "--schemas", str(schema_path), "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.read_lock()["servers"][0]["status"], "revoked")
        self.register_trusted()
        self.assertEqual(self.read_lock()["servers"][0]["status"], "trusted")

        missing_root = self.root / "empty"
        missing_root.mkdir()
        proc = self.run_cli("block", "ghost", "--root", str(missing_root))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("block refused", proc.stdout)
        self.assertFalse((missing_root / "state" / "mcp-trust.json").exists())
        proc = self.run_cli("revoke", "ghost", "--root", str(missing_root))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("revoke refused", proc.stdout)
        self.assertFalse((missing_root / "state" / "mcp-trust.json").exists())

    def test_list_and_status(self):
        proc = self.run_cli("list", "--json", "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(json.loads(proc.stdout), {"schema": 1, "servers": []})
        proc = self.run_cli("status", "--json", "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        status = json.loads(proc.stdout)
        self.assertEqual(status["schema"], 1)
        self.assertFalse(status["exists"])
        self.assertEqual(status["servers"], 0)
        self.assertEqual(status["counts"], {"trusted": 0, "untrusted": 0,
                                             "blocked": 0, "revoked": 0})
        self.assertFalse(self.lock.exists())

        self.register_trusted("demo")
        self.register_trusted("second", by=None)
        self.run_cli("block", "second", "--root", str(self.root))
        proc = self.run_cli("list", "--json", "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        listed = json.loads(proc.stdout)
        self.assertEqual(listed, self.read_lock())
        self.assertEqual([item["name"] for item in listed["servers"]], ["demo", "second"])
        proc = self.run_cli("list", "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("demo: trusted", proc.stdout)
        self.assertIn("second: blocked", proc.stdout)
        self.assertIn("mcp-trust list: 2 servers", proc.stdout)
        proc = self.run_cli("status", "--json", "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        status = json.loads(proc.stdout)
        self.assertTrue(status["exists"])
        self.assertEqual(status["servers"], 2)
        self.assertEqual(status["counts"], {"trusted": 1, "untrusted": 0,
                                             "blocked": 1, "revoked": 0})
        proc = self.run_cli("status", "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("trusted 1", proc.stdout)
        self.assertIn("blocked 1", proc.stdout)

    def test_broken_or_invalid_json_exits_2(self):
        schema_path = self.schemas_file()
        manifest = self.manifest()
        cases = (
            "{not json",
            '{"schema": 1, "schema": 1, "servers": []}',
            '{"schema": 1, "servers": [], "extra": NaN}',
            json.dumps({"schema": 2, "servers": []}),
            json.dumps({"schema": True, "servers": []}),
            json.dumps({"schema": 1, "servers": {}}),
            json.dumps({"schema": 1, "servers": [], "extra": 1}),
            json.dumps({"schema": 1, "servers": [{"name": "demo"}]}),
            json.dumps({"schema": 1, "servers": [{
                "name": "demo", "command": "python", "status": "unknown",
                "schemas": {}, "updated_at": "2026-12-25T00:00:00Z"}]}),
            json.dumps({"schema": 1, "servers": [{
                "name": "demo", "command": "python", "status": "trusted",
                "schemas": {"tool": "not-a-hash"}, "updated_at": "2026-12-25T00:00:00Z"}]}),
            json.dumps({"schema": 1, "servers": [{
                "name": "demo", "command": "python", "status": "trusted",
                "schemas": {}, "updated_at": "2026-12-25T00:00:00Z", "always_allow": True}]}),
        )
        self.lock.parent.mkdir(parents=True, exist_ok=True)
        for text in cases:
            with self.subTest(text=text[:60]):
                self.lock.write_text(text, encoding="utf-8")
                commands = (
                    ("list",), ("status",), ("verify", str(manifest)),
                    ("block", "demo"), ("revoke", "demo"),
                    ("register", "demo", "--command", "python",
                     "--schemas", str(schema_path), "--by", "alice"),
                )
                for command in commands:
                    proc = self.run_cli(*command, root=self.root)
                    self.assertEqual(proc.returncode, 2,
                                     (command, proc.stdout, proc.stderr))
                self.assertEqual(self.lock.read_text(encoding="utf-8"), text)

        self.lock.unlink()
        bad_schemas = self.root / "broken.json"
        bad_schemas.write_text("{not json", encoding="utf-8")
        proc = self.run_cli("register", "demo", "--command", "python",
                             "--schemas", str(bad_schemas), "--by", "alice",
                             root=self.root)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        proc = self.run_cli("register", "demo", "--command", "python",
                             "--schemas", str(self.root / "absent.json"), "--by", "alice",
                             root=self.root)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        bad_manifest = self.root / "bad-manifest.json"
        bad_manifest.write_text("{not json", encoding="utf-8")
        proc = self.run_cli("verify", str(bad_manifest), root=self.root)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertFalse(self.lock.exists())

    def test_lock_option_and_atomic_write(self):
        custom = self.root / "nested" / "custom.json"
        schema_path = self.schemas_file()
        default_lock = self.root / "state" / "mcp-trust.json"
        proc = self.run_cli(
            "--root", str(self.root), "--lock", str(custom),
            "register", "demo", "--command", "python", "--schemas", str(schema_path),
            "--by", "alice")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(custom.is_file())
        self.assertFalse(default_lock.exists())
        self.assertEqual([path.name for path in custom.parent.iterdir()], ["custom.json"])

        proc = self.run_cli(
            "register", "second", "--command", "node", "--schemas", str(schema_path),
            "--by", "bob", "--root", str(self.root), "--lock", str(custom))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual([item["name"] for item in self.read_lock(custom)["servers"]],
                         ["demo", "second"])
        self.assertEqual(sorted(path.name for path in custom.parent.iterdir()),
                         ["custom.json"])
        self.assertEqual(self.read_lock(custom), mcp_trust.load_registry(custom))

        original = custom.read_text(encoding="utf-8")
        custom.write_text("{broken", encoding="utf-8")
        proc = self.run_cli(
            "register", "third", "--command", "python", "--schemas", str(schema_path),
            "--by", "bob", "--root", str(self.root), "--lock", str(custom))
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual(custom.read_text(encoding="utf-8"), "{broken")
        self.assertEqual(sorted(path.name for path in custom.parent.iterdir()),
                         ["custom.json"])
        custom.write_text(original, encoding="utf-8")

    def test_api_validation_and_optional_record_fields(self):
        self.assertEqual(
            mcp_trust.fingerprint_tools({"tools": {"search": SEARCH_SCHEMA},
                                           "always_allow": False}),
            {"search": mcp_trust.fingerprint_schema(SEARCH_SCHEMA)})
        self.assertEqual(
            mcp_trust.extract_tools([{"name": "search", "inputSchema": SEARCH_SCHEMA}]),
            {"search": SEARCH_SCHEMA})
        for kwargs in (
            {"name": "bad name", "command": "python", "schemas": {"s": SEARCH_SCHEMA}},
            {"name": "ok", "command": "", "schemas": {"s": SEARCH_SCHEMA}},
            {"name": "ok", "command": "python", "schemas": 42},
            {"name": "ok", "command": "python", "schemas": {"s": SEARCH_SCHEMA},
             "args": "server.py"},
            {"name": "ok", "command": "python", "schemas": {"s": SEARCH_SCHEMA},
             "by": "x" * 129},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                mcp_trust.register_server(self.root, None, **kwargs)
        self.assertFalse(self.lock.exists())

        digest = mcp_trust.fingerprint_schema(SEARCH_SCHEMA)
        normalized = mcp_trust.validate_registry({
            "schema": 1,
            "servers": [{
                "name": "demo",
                "command": "python",
                "status": "trusted",
                "schemas": {"search": digest},
                "updated_at": "2026-12-25T00:00:00Z",
            }],
        })
        record = normalized["servers"][0]
        self.assertEqual(record["args"], [])
        self.assertIsNone(record["approved_by"])
        self.assertIsNone(mcp_trust.register_server(
            self.root, None, "demo", "python", {"search": SEARCH_SCHEMA}, by=None
        )["server"]["approved_by"])

        with self.assertRaises(ValueError):
            mcp_trust.verify_manifest(self.root, None, self.write_json("bad-manifest.json", [1]))
        with self.assertRaises(ValueError):
            mcp_trust.verify_manifest(self.root, None, self.write_json(
                "no-name.json", {"tools": {"search": SEARCH_SCHEMA}}))
        no_tools = self.write_json(
            "no-tools.json", {"server": "demo", "command": "python"})
        with self.assertRaises(ValueError):
            mcp_trust.verify_manifest(self.root, None, no_tools)
        proc = self.run_cli("verify", str(no_tools), "--root", str(self.root))
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
