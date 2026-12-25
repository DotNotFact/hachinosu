import json
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "extension_registry.py"
sys.path.insert(0, str(ROOT / "tools"))
import extension_registry

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
EXPECTED_FIELDS = {
    "name", "kind", "version", "origin",
    "status", "registered_at", "disposed_at",
}


class ExtensionRegistryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.state = self.root / "state"
        self.registry_path = self.state / "extensions.json"
        self.registry = extension_registry.ExtensionRegistry(
            registry_path=self.registry_path)

    def entry(self, name="demo", kind="skill", version="1.0.0",
              origin="skills/demo"):
        return {"name": name, "kind": kind, "version": version, "origin": origin}

    def read_registry(self, path=None):
        target = Path(path) if path else self.registry_path
        return json.loads(target.read_text(encoding="utf-8"))

    def run_cli(self, *args, root=None, registry=None):
        command = [sys.executable, "-B", "-X", "utf8", str(TOOL), *args]
        if root is not None:
            command.extend(["--root", str(root)])
        if registry is not None:
            command.extend(["--registry", str(registry)])
        return subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8",
            errors="replace", cwd=str(self.root), check=False)

    def test_register_all_kinds_and_fields(self):
        for kind, name in (("skill", "review"), ("plugin", "checkpoint"),
                            ("mcp", "search-server")):
            result = self.registry.register(
                self.entry(name=name, kind=kind, origin=f"local/{name}"))
            self.assertEqual(result["code"], 0)
            self.assertTrue(result["ok"])
            self.assertFalse(result["already_registered"])
            record = result["extension"]
            self.assertEqual(set(record), EXPECTED_FIELDS)
            self.assertEqual(record["name"], name)
            self.assertEqual(record["kind"], kind)
            self.assertEqual(record["version"], "1.0.0")
            self.assertEqual(record["origin"], f"local/{name}")
            self.assertEqual(record["status"], "registered")
            self.assertIsNone(record["disposed_at"])
            self.assertRegex(record["registered_at"], TS_RE)
        stored = self.read_registry()
        self.assertEqual(stored["schema"], 1)
        self.assertEqual([item["name"] for item in stored["extensions"]],
                         ["checkpoint", "review", "search-server"])

    def test_register_identical_is_idempotent(self):
        first = self.registry.register(self.entry())
        second = self.registry.register(self.entry())
        self.assertEqual(first["code"], 0)
        self.assertEqual(second["code"], 0)
        self.assertFalse(first["already_registered"])
        self.assertTrue(second["already_registered"])
        self.assertEqual(first["extension"], second["extension"])
        self.assertEqual(len(self.registry.list()), 1)
        self.assertEqual(len(self.read_registry()["extensions"]), 1)

    def test_register_same_name_different_declaration_refused(self):
        self.assertEqual(self.registry.register(self.entry())["code"], 0)
        for change in ({"version": "2.0.0"}, {"origin": "skills/other"},
                         {"kind": "plugin"}):
            result = self.registry.register(self.entry(**change))
            self.assertEqual(result["code"], 1)
            self.assertFalse(result["ok"])
            self.assertIn("already registered", result["reason"])
            self.assertEqual(result["extension"]["version"], "1.0.0")
            self.assertEqual(self.registry.list()[0]["version"], "1.0.0")
        self.assertEqual(len(self.read_registry()["extensions"]), 1)

    def test_register_validation_errors(self):
        bad_entries = [
            {"kind": "skill", "version": "1", "origin": "x"},
            {"name": "demo", "kind": "skill", "version": "1"},
            {"name": "demo", "kind": "skill", "version": "1", "origin": "x",
             "status": "disposed"},
            {"name": "demo", "kind": "other", "version": "1", "origin": "x"},
            {"name": "../demo", "kind": "skill", "version": "1", "origin": "x"},
            {"name": "demo", "kind": "skill", "version": "1", "origin": "  "},
            {"name": "demo", "kind": "skill", "version": "1\n2", "origin": "x"},
            "not-an-object",
        ]
        for entry in bad_entries:
            with self.assertRaises(extension_registry.ExtensionError):
                self.registry.register(entry)
        self.assertFalse(self.registry_path.exists())

    def test_list_returns_sorted_deep_copies(self):
        self.registry.register(self.entry(name="zeta", origin="skills/zeta"))
        self.registry.register(self.entry(name="alpha", origin="skills/alpha"))
        listed = self.registry.list()
        self.assertEqual([item["name"] for item in listed], ["alpha", "zeta"])
        listed[0]["status"] = "disposed"
        listed[0]["origin"] = "changed"
        fresh = self.registry.list()
        self.assertEqual(fresh[0]["status"], "registered")
        self.assertEqual(fresh[0]["origin"], "skills/alpha")

    def test_dispose_unknown_refused_without_cleanup(self):
        calls = []
        result = self.registry.dispose("ghost", cleanup=lambda: calls.append(1))
        self.assertEqual(result["code"], 1)
        self.assertFalse(result["ok"])
        self.assertIsNone(result["extension"])
        self.assertFalse(result["cleanup_ran"])
        self.assertEqual(calls, [])
        self.assertIn("unknown extension", result["reason"])

    def test_dispose_runs_cleanup_once_and_is_idempotent(self):
        self.registry.register(self.entry())
        calls = []

        def cleanup():
            calls.append("run")

        first = self.registry.dispose("demo", cleanup=cleanup)
        self.assertEqual(first["code"], 0)
        self.assertTrue(first["ok"])
        self.assertFalse(first["already_disposed"])
        self.assertTrue(first["cleanup_ran"])
        self.assertEqual(first["extension"]["status"], "disposed")
        self.assertRegex(first["extension"]["disposed_at"], TS_RE)
        self.assertEqual(calls, ["run"])

        second = self.registry.dispose("demo", cleanup=cleanup)
        self.assertEqual(second["code"], 0)
        self.assertTrue(second["already_disposed"])
        self.assertFalse(second["cleanup_ran"])
        self.assertEqual(second["extension"]["disposed_at"],
                         first["extension"]["disposed_at"])
        self.assertEqual(calls, ["run"])
        stored = self.read_registry()["extensions"][0]
        self.assertEqual(stored["status"], "disposed")
        self.assertEqual(stored["disposed_at"], first["extension"]["disposed_at"])

    def test_dispose_passes_record_copy_to_one_argument_cleanup(self):
        self.registry.register(self.entry())
        seen = []

        def cleanup(record):
            seen.append(dict(record))
            record["status"] = "mutated"
            record["origin"] = "mutated"

        result = self.registry.dispose("demo", cleanup=cleanup)
        self.assertEqual(result["code"], 0)
        self.assertTrue(result["cleanup_ran"])
        self.assertEqual(seen[0]["name"], "demo")
        self.assertEqual(seen[0]["status"], "registered")
        stored = self.read_registry()["extensions"][0]
        self.assertEqual(stored["status"], "disposed")
        self.assertEqual(stored["origin"], "skills/demo")

    def test_dispose_without_cleanup_does_not_delete_files(self):
        skill_dir = self.root / "skills" / "demo"
        skill_dir.mkdir(parents=True)
        own_file = skill_dir / "SKILL.md"
        own_file.write_text("---\nname: demo\n---\n", encoding="utf-8")
        unrelated = self.root / "unrelated.txt"
        unrelated.write_text("keep me\n", encoding="utf-8")
        self.registry.register(self.entry())
        result = self.registry.dispose("demo")
        self.assertEqual(result["code"], 0)
        self.assertFalse(result["cleanup_ran"])
        self.assertEqual(result["extension"]["status"], "disposed")
        self.assertTrue(own_file.is_file())
        self.assertTrue(unrelated.is_file())

    def test_dispose_cleanup_failure_keeps_registered_and_can_retry(self):
        self.registry.register(self.entry())

        def failing():
            raise RuntimeError("cleanup failed")

        with self.assertRaisesRegex(RuntimeError, "cleanup failed"):
            self.registry.dispose("demo", cleanup=failing)
        record = self.registry.list()[0]
        self.assertEqual(record["status"], "registered")
        self.assertIsNone(record["disposed_at"])

        calls = []
        result = self.registry.dispose("demo", cleanup=lambda: calls.append(1))
        self.assertEqual(result["code"], 0)
        self.assertTrue(result["cleanup_ran"])
        self.assertEqual(calls, [1])

    def test_dispose_cleanup_may_use_registry_without_deadlock(self):
        # Cleanup исполняется ВНЕ лока реестра: вызов register/dispose из
        # cleanup не должен дедлокиться на файловом замке (№127, P2).
        # До фикса (cleanup под локом) поток виснал бы -> join по таймауту.
        self.registry.register(self.entry())
        done = []

        def cleanup():
            result = self.registry.register(
                self.entry(name="helper", origin="skills/helper"))
            done.append(result["code"])

        worker = threading.Thread(
            target=lambda: self.registry.dispose("demo", cleanup=cleanup))
        worker.daemon = True
        worker.start()
        worker.join(timeout=10)
        self.assertFalse(worker.is_alive(),
                         "dispose завис: cleanup под локом реестра")
        self.assertEqual(done, [0])
        statuses = {row["name"]: row["status"] for row in self.registry.list()}
        self.assertEqual(statuses["demo"], "disposed")
        self.assertEqual(statuses["helper"], "registered")

    def test_dispose_rejects_non_callable_cleanup(self):
        self.registry.register(self.entry())
        with self.assertRaises(extension_registry.ExtensionError):
            self.registry.dispose("demo", cleanup="not-callable")
        self.assertEqual(self.registry.list()[0]["status"], "registered")

    def test_reregister_after_dispose(self):
        self.registry.register(self.entry())
        self.registry.dispose("demo")
        same = self.registry.register(self.entry())
        self.assertEqual(same["code"], 0)
        self.assertTrue(same["already_registered"])
        self.assertEqual(same["extension"]["status"], "disposed")
        changed = self.registry.register(self.entry(version="2.0.0"))
        self.assertEqual(changed["code"], 1)
        self.assertEqual(len(self.read_registry()["extensions"]), 1)

    def test_atomic_write_sorted_no_temp_files_and_lock_present(self):
        self.registry.register(self.entry(name="beta", origin="skills/beta"))
        other = extension_registry.ExtensionRegistry(
            registry_path=self.registry_path)
        other.register(self.entry(name="alpha", origin="skills/alpha"))
        leftovers = [path.name for path in self.state.iterdir()
                      if ".tmp-" in path.name]
        self.assertEqual(leftovers, [])
        self.assertTrue((self.state / "extensions.json.lock").exists())
        stored = self.read_registry()
        self.assertEqual([item["name"] for item in stored["extensions"]],
                         ["alpha", "beta"])

    def test_strict_json_rejects_duplicate_keys_and_nan(self):
        self.state.mkdir(parents=True)
        duplicate = ('{"schema": 1, "extensions": [], "schema": 1}')
        self.registry_path.write_text(duplicate, encoding="utf-8")
        with self.assertRaises(extension_registry.ExtensionError):
            self.registry.list()
        nan = '{"schema": 1, "extensions": NaN}'
        self.registry_path.write_text(nan, encoding="utf-8")
        with self.assertRaises(extension_registry.ExtensionError):
            self.registry.list()

    def test_invalid_registry_document_rejected(self):
        self.state.mkdir(parents=True)
        bad_documents = [
            {"schema": 2, "extensions": []},
            {"schema": 1, "extensions": [], "extra": 1},
            {"schema": 1, "extensions": [{"name": "demo"}]},
            {"schema": 1, "extensions": [
                self.entry(), dict(self.entry())]},
            {"schema": 1, "extensions": [
                {**self.entry(), "status": "registered",
                 "registered_at": "2026-12-25T00:00:00Z",
                 "disposed_at": "2026-12-25T00:00:01Z"}]},
        ]
        for index, document in enumerate(bad_documents):
            self.registry_path.write_text(
                json.dumps(document), encoding="utf-8")
            with self.subTest(index=index):
                with self.assertRaises(extension_registry.ExtensionError):
                    self.registry.list()

    def test_module_level_functions(self):
        result = extension_registry.register(
            self.entry(name="demo", origin="skills/demo"), root=self.root)
        self.assertEqual(result["code"], 0)
        self.assertTrue(self.registry_path.is_file())
        listed = extension_registry.list(root=self.root)
        self.assertEqual([item["name"] for item in listed], ["demo"])
        calls = []
        disposed = extension_registry.dispose(
            "demo", cleanup=lambda: calls.append(1), root=self.root)
        self.assertEqual(disposed["code"], 0)
        self.assertTrue(disposed["cleanup_ran"])
        self.assertEqual(calls, [1])

    def test_cli_register_list_dispose_roundtrip(self):
        proc = self.run_cli(
            "register", "review", "--kind", "skill", "--version", "1.2.3",
            "--origin", "skills/review", "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("registered: review", proc.stdout)

        listed = self.run_cli("list", "--json", "--root", str(self.root))
        self.assertEqual(listed.returncode, 0, listed.stdout + listed.stderr)
        document = json.loads(listed.stdout)
        self.assertEqual(document["schema"], 1)
        self.assertEqual(len(document["extensions"]), 1)
        self.assertEqual(document["extensions"][0]["status"], "registered")

        disposed = self.run_cli(
            "dispose", "review", "--json", "--root", str(self.root))
        self.assertEqual(disposed.returncode, 0, disposed.stdout + disposed.stderr)
        result = json.loads(disposed.stdout)
        self.assertTrue(result["ok"])
        self.assertEqual(result["extension"]["status"], "disposed")
        self.assertRegex(result["extension"]["disposed_at"], TS_RE)

        again = self.run_cli(
            "dispose", "review", "--json", "--root", str(self.root))
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertTrue(json.loads(again.stdout)["already_disposed"])

        text_list = self.run_cli("list", "--root", str(self.root))
        self.assertEqual(text_list.returncode, 0)
        self.assertIn("review: disposed", text_list.stdout)

    def test_cli_register_entry_json_and_positional_json(self):
        entry = json.dumps(self.entry(name="mcp-demo", kind="mcp",
                                       origin="https://example.invalid/mcp"))
        proc = self.run_cli("register", "--entry", entry, "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.dumps(self.entry(name="skill-demo", kind="skill",
                                         origin="skills/demo"))
        proc2 = self.run_cli("register", payload, "--root", str(self.root))
        self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
        names = [item["name"] for item in self.registry.list()]
        self.assertEqual(names, ["mcp-demo", "skill-demo"])

    def test_cli_exit_codes(self):
        ok = self.run_cli(
            "register", "demo", "--kind", "skill", "--version", "1.0.0",
            "--origin", "skills/demo", "--root", str(self.root))
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)

        conflict = self.run_cli(
            "register", "demo", "--kind", "skill", "--version", "2.0.0",
            "--origin", "skills/demo", "--root", str(self.root))
        self.assertEqual(conflict.returncode, 1, conflict.stdout + conflict.stderr)
        self.assertIn("FAIL: register refused", conflict.stdout)

        unknown = self.run_cli(
            "dispose", "ghost", "--json", "--root", str(self.root))
        self.assertEqual(unknown.returncode, 1, unknown.stdout + unknown.stderr)
        self.assertEqual(json.loads(unknown.stdout)["code"], 1)

        invalid_kind = self.run_cli(
            "register", "other", "--kind", "bogus", "--version", "1.0.0",
            "--origin", "x", "--root", str(self.root))
        self.assertEqual(invalid_kind.returncode, 2)

        missing = self.run_cli(
            "register", "other", "--kind", "skill", "--root", str(self.root))
        self.assertEqual(missing.returncode, 2)

    def test_cli_corrupt_registry_exit_2(self):
        self.state.mkdir(parents=True)
        self.registry_path.write_text("{broken", encoding="utf-8")
        proc = self.run_cli("list", "--json", "--root", str(self.root))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("extension-registry failed", proc.stderr)

    def test_cli_explicit_registry_path(self):
        custom = self.root / "custom" / "registry.json"
        proc = self.run_cli(
            "register", "plugin-a", "--kind", "plugin", "--version", "0.1.0",
            "--origin", "plugins/a", "--registry", str(custom))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(custom.is_file())
        self.assertFalse(self.registry_path.exists())
        listed = self.run_cli("list", "--json", "--registry", str(custom))
        self.assertEqual(listed.returncode, 0, listed.stdout + listed.stderr)
        self.assertEqual(
            json.loads(listed.stdout)["extensions"][0]["name"], "plugin-a")


if __name__ == "__main__":
    unittest.main()
