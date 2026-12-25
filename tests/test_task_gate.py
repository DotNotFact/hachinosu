import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "task_gate.py"
sys.path.insert(0, str(ROOT / "tools"))
import task_gate


class TaskGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "tests").mkdir()
        (self.root / "tools").mkdir()
        (self.root / "tools" / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")

    def contract(self, test_name="test_sample.py", passing=True):
        test = self.root / "tests" / test_name
        test.write_text(
            "import unittest\n"
            "class Sample(unittest.TestCase):\n"
            "    def test_sample(self):\n"
            + ("        self.assertTrue(True)\n" if passing else "        self.fail('expected failure')\n"),
            encoding="utf-8")
        relative = f"tests/{test_name}"
        return {
            "id": "sample-task",
            "title": "Sample",
            "goal": "Run one small test",
            "acceptance": "The pinned test passes",
            "free_only": True,
            "files": ["tools/sample.py", relative],
            "tests": [relative],
            "test_sha256": {relative: hashlib.sha256(test.read_bytes()).hexdigest()},
            "budget": {"seconds": 30, "tokens": 1000, "usd": 0},
        }

    def test_validate_rejects_paid_and_missing_hash(self):
        contract = self.contract()
        contract["budget"]["usd"] = 1
        with self.assertRaises(ValueError):
            task_gate.validate(contract)
        contract = self.contract()
        del contract["test_sha256"]
        with self.assertRaises(ValueError):
            task_gate.validate(contract)

    def test_run_records_real_exit_codes(self):
        passing = self.contract()
        evidence = self.root / "passing.jsonl"
        result = task_gate.run_tests(passing, self.root, evidence)
        self.assertEqual(result["gate"], "ok")
        self.assertEqual(result["tests"][0]["exit_code"], 0)
        self.assertEqual(json.loads(evidence.read_text(encoding="utf-8"))["gate"], "ok")
        failing = self.contract("test_failing.py", passing=False)
        failing["id"] = "failing-task"
        result = task_gate.run_tests(failing, self.root, self.root / "failing.jsonl")
        self.assertEqual(result["gate"], "fail")
        self.assertEqual(result["tests"][0]["exit_code"], 1)

    def test_hash_mismatch_blocks_execution(self):
        contract = self.contract()
        (self.root / "tests" / "test_sample.py").write_text("changed", encoding="utf-8")
        with self.assertRaises(ValueError):
            task_gate.run_tests(contract, self.root, self.root / "evidence.jsonl")
        self.assertFalse((self.root / "evidence.jsonl").exists())

    def test_hash_mismatch_does_not_execute_test(self):
        test = self.root / "tests" / "test_marker.py"
        marker = self.root / "marker.txt"
        test.write_text(
            "import pathlib, unittest\n"
            "class Marker(unittest.TestCase):\n"
            "    def test_marker(self):\n"
            f"        pathlib.Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n",
            encoding="utf-8")
        relative = "tests/test_marker.py"
        contract = {
            "id": "marker-task", "title": "Marker", "goal": "No execution on mismatch",
            "acceptance": "Marker absent", "free_only": True,
            "files": [relative], "tests": [relative],
            "test_sha256": {relative: hashlib.sha256(b"stale").hexdigest()},
            "budget": {"seconds": 30, "tokens": 1000, "usd": 0},
        }
        with self.assertRaises(ValueError):
            task_gate.run_tests(contract, self.root, self.root / "evidence.jsonl")
        self.assertFalse(marker.exists())

    def test_test_changed_during_run_blocks_evidence(self):
        test = self.root / "tests" / "test_mutates.py"
        test.write_text(
            "import pathlib, unittest\n"
            "class Sample(unittest.TestCase):\n"
            "    def test_sample(self):\n"
            "        path = pathlib.Path(__file__)\n"
            "        path.write_text(path.read_text(encoding='utf-8') + '# changed\\n', encoding='utf-8')\n"
            "        self.assertTrue(True)\n",
            encoding="utf-8")
        relative = "tests/test_mutates.py"
        contract = {
            "id": "mutating-task", "title": "Mutating", "goal": "Detect test change",
            "acceptance": "Changed test is rejected", "free_only": True,
            "files": [relative], "tests": [relative],
            "test_sha256": {relative: hashlib.sha256(test.read_bytes()).hexdigest()},
            "budget": {"seconds": 30, "tokens": 1000, "usd": 0},
        }
        evidence = self.root / "evidence.jsonl"
        with self.assertRaises(ValueError):
            task_gate.run_tests(contract, self.root, evidence)
        self.assertFalse(evidence.exists())

    def test_forbidden_scope_is_rejected(self):
        for bad in (".env", "/etc/passwd", "State/secret.env", ".ENV", "C:secret",
                     "tests/./test_sample.py"):
            contract = self.contract()
            contract["files"] = [bad, "tests/test_sample.py"] if bad != "tests/./test_sample.py" \
                else ["tests/test_sample.py", bad]
            with self.assertRaises(ValueError):
                task_gate.validate(contract)
        contract = self.contract()
        contract["paid"] = 1
        with self.assertRaises(ValueError):
            task_gate.validate(contract)

    def full_contract(self):
        return {
            "schema": 1,
            "id": "HN-042",
            "goal": "Отклонять повторный URL в collector",
            "risk": "low",
            "data_class": "private",
            "base_commit": "a" * 40,
            "skill": "review",
            "allowed_paths": ["tools/sync/**", "tests/sync/**"],
            "protected_paths": ["tools/slop_gate.py", "tiers.toml", "skills.lock.json"],
            "preconditions": [{"cmd": ["git", "diff", "--quiet"], "expect_exit": 0}],
            "acceptance": [
                {"id": "A1", "cmd": ["python", "-m", "unittest", "tests.sync.test_dedup"],
                 "expect_exit": 0, "timeout_s": 30}
            ],
            "invariants": ["url_hash уникален"],
            "limits": {"attempts": 3, "wall_s": 900,
                        "input_tokens": 120000, "output_tokens": 16000},
            "compensation": [],
            "human_approval": [],
        }

    def evidence(self):
        return {
            "task_id": "HN-042",
            "attempt": 1,
            "contract_sha256": "b" * 64,
            "base_commit": "a" * 40,
            "diff_sha256": "c" * 64,
            "checks": [{
                "id": "A1",
                "cmd": ["python", "-m", "unittest", "tests.sync.test_dedup"],
                "exit": 0,
                "duration_ms": 1250,
                "log_sha256": "d" * 64,
            }],
            "gate_findings": [],
            "artifacts": ["state/tasks/HN-042/check-A1.log"],
            "verdict": "pass",
        }

    def run_cli(self, *args, stdin=None):
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(TOOL), *args],
            input="" if stdin is None else stdin,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=ROOT, check=False)

    def test_full_task_contract_validates(self):
        contract = self.full_contract()
        checked = task_gate.validate(contract)
        self.assertEqual(checked["schema"], 1)
        self.assertEqual(checked["id"], "HN-042")
        self.assertEqual(checked["allowed_paths"], ["tools/sync/**", "tests/sync/**"])
        self.assertEqual(checked["acceptance"][0]["timeout_s"], 30)
        self.assertEqual(checked["limits"]["attempts"], 3)
        contract["base_commit"] = "f" * 64
        self.assertEqual(task_gate.validate(contract)["base_commit"], "f" * 64)

    def test_full_task_missing_and_unknown_fields_rejected(self):
        for field in task_gate.TASK_FIELDS:
            contract = self.full_contract()
            del contract[field]
            with self.assertRaises(ValueError):
                task_gate.validate(contract)
        contract = self.full_contract()
        contract["extra"] = True
        with self.assertRaises(ValueError):
            task_gate.validate(contract)

    def test_full_task_paid_and_usd_are_forbidden(self):
        for mutate in (
            lambda c: c.update({"paid": True}),
            lambda c: c.update({"usd": 1}),
            lambda c: c["limits"].update({"usd": 1}),
            lambda c: c.update({"budget": {"seconds": 30, "tokens": 1, "usd": 1}}),
        ):
            contract = self.full_contract()
            mutate(contract)
            with self.assertRaises(ValueError):
                task_gate.validate(contract)
        compact = self.contract()
        compact["budget"]["usd"] = 0.01
        with self.assertRaises(ValueError):
            task_gate.validate(compact)
        compact = self.contract()
        compact["paid"] = True
        with self.assertRaises(ValueError):
            task_gate.validate(compact)

    def test_full_task_path_escape_and_secrets_rejected(self):
        bad_paths = [
            "../outside", "/etc/passwd", "\\windows\\system32", "C:/secret",
            "tools/../secret", "state/tasks/x", "local/x", "projects/x",
            "inbox/x", ".git/config", ".env", "tools/.env.local",
            "keys/server.pem", "keys/id_rsa", "secrets/token.txt",
            "**", "*/x", "tools//x", "tools/./x", "~/x",
        ]
        for bad in bad_paths:
            for field in ("allowed_paths", "protected_paths"):
                contract = self.full_contract()
                contract[field] = [bad]
                with self.assertRaises(ValueError, msg=f"{field}:{bad}"):
                    task_gate.validate(contract)
        for value in ("tools/sync/**", [], ["tools/sync/**", "tools/sync/**"]):
            contract = self.full_contract()
            contract["allowed_paths"] = value
            with self.assertRaises(ValueError):
                task_gate.validate(contract)

    def test_full_task_field_types_and_ranges_rejected(self):
        cases = [
            lambda c: c.update({"schema": 2}),
            lambda c: c.update({"schema": True}),
            lambda c: c.update({"id": "bad/id"}),
            lambda c: c.update({"goal": " "}),
            lambda c: c.update({"risk": "extreme"}),
            lambda c: c.update({"data_class": "top-secret"}),
            lambda c: c.update({"base_commit": "abc123"}),
            lambda c: c.update({"base_commit": "A" * 40}),
            lambda c: c.update({"skill": "../review"}),
            lambda c: c.update({"preconditions": [{"cmd": "git diff", "expect_exit": 0}]}),
            lambda c: c.update({"preconditions": [{"cmd": ["git", "diff"]}]}),
            lambda c: c.update({"preconditions": [{"cmd": ["git", "diff"], "expect_exit": 256}]}),
            lambda c: c["acceptance"][0].update({"timeout_s": 0}),
            lambda c: c["acceptance"][0].pop("timeout_s"),
            lambda c: c["acceptance"][0].update({"expect_exit": -1}),
            lambda c: c["acceptance"].append(dict(c["acceptance"][0])),
            lambda c: c.update({"acceptance": []}),
            lambda c: c.update({"invariants": [""]}),
            lambda c: c.update({"limits": {"attempts": 3, "wall_s": 900}}),
            lambda c: c["limits"].update({"attempts": 0}),
            lambda c: c["limits"].update({"attempts": 21}),
            lambda c: c["limits"].update({"wall_s": 0}),
            lambda c: c["limits"].update({"input_tokens": -1}),
            lambda c: c["limits"].update({"output_tokens": True}),
            lambda c: c.update({"compensation": [1]}),
            lambda c: c.update({"human_approval": [" "]}),
        ]
        for mutate in cases:
            contract = self.full_contract()
            mutate(contract)
            with self.assertRaises(ValueError):
                task_gate.validate(contract)

    def test_compact_contract_backward_compatible(self):
        contract = self.contract()
        contract["claim_id"] = "claim-1"
        checked = task_gate.validate(contract)
        self.assertEqual(set(checked), {"id", "files", "tests", "test_sha256", "budget"})
        self.assertEqual(checked["budget"], {"seconds": 30, "tokens": 1000, "usd": 0})
        full = self.full_contract()
        with self.assertRaises(ValueError):
            task_gate.run_tests(full, self.root, self.root / "full.jsonl")
        self.assertFalse((self.root / "full.jsonl").exists())

    def test_valid_evidence_validates(self):
        evidence = self.evidence()
        checked = task_gate.validate_evidence(evidence)
        self.assertEqual(checked["task_id"], "HN-042")
        self.assertEqual(checked["attempt"], 1)
        self.assertEqual(checked["checks"][0]["log_sha256"], "d" * 64)
        self.assertEqual(checked["verdict"], "pass")
        evidence["base_commit"] = "f" * 64
        self.assertEqual(task_gate.validate_evidence(evidence)["base_commit"], "f" * 64)
        for verdict in ("fail", "insufficient_evidence", "blocked", "rejected", "error"):
            evidence = self.evidence()
            evidence["verdict"] = verdict
            self.assertEqual(task_gate.validate_evidence(evidence)["verdict"], verdict)

    def test_evidence_missing_and_unknown_fields_rejected(self):
        for field in task_gate.EVIDENCE_FIELDS:
            evidence = self.evidence()
            del evidence[field]
            with self.assertRaises(ValueError):
                task_gate.validate_evidence(evidence)
        evidence = self.evidence()
        evidence["extra"] = 1
        with self.assertRaises(ValueError):
            task_gate.validate_evidence(evidence)
        with self.assertRaises(ValueError):
            task_gate.validate_evidence([])

    def test_evidence_invalid_attempt_and_verdict(self):
        for attempt in (-1, 0, True, "1", 1.5):
            evidence = self.evidence()
            evidence["attempt"] = attempt
            with self.assertRaises(ValueError):
                task_gate.validate_evidence(evidence)
        for verdict in ("ok", "PASS", "unknown", "", None, 1):
            evidence = self.evidence()
            evidence["verdict"] = verdict
            with self.assertRaises(ValueError):
                task_gate.validate_evidence(evidence)

    def test_evidence_hashes_strict_64_hex(self):
        for field in ("contract_sha256", "diff_sha256"):
            for bad in ("a" * 63, "a" * 65, "g" * 64, "A" * 64, "", None):
                evidence = self.evidence()
                evidence[field] = bad
                with self.assertRaises(ValueError):
                    task_gate.validate_evidence(evidence)
        for bad in ("abc", "a" * 39, "a" * 41, "z" * 64, "A" * 64):
            evidence = self.evidence()
            evidence["base_commit"] = bad
            with self.assertRaises(ValueError):
                task_gate.validate_evidence(evidence)
        for bad in ("a" * 63, "g" * 64, "A" * 64):
            evidence = self.evidence()
            evidence["checks"][0]["log_sha256"] = bad
            with self.assertRaises(ValueError):
                task_gate.validate_evidence(evidence)

    def test_evidence_checks_and_paths_rejected(self):
        cases = [
            lambda e: e["checks"][0].pop("log_sha256"),
            lambda e: e["checks"][0].update({"exit": -1}),
            lambda e: e["checks"][0].update({"exit": True}),
            lambda e: e["checks"][0].update({"duration_ms": -1}),
            lambda e: e["checks"][0].update({"duration_ms": True}),
            lambda e: e["checks"][0].update({"cmd": "python -m unittest"}),
            lambda e: e["checks"][0].update({"cmd": []}),
            lambda e: e["checks"][0].update({"id": "../A1"}),
            lambda e: e["checks"].append(dict(e["checks"][0])),
            lambda e: e.update({"check": []}),
            lambda e: e.update({"gate_findings": "clean"}),
            lambda e: e.update({"gate_findings": [""]}),
            lambda e: e.update({"artifacts": ["/etc/passwd"]}),
            lambda e: e.update({"artifacts": ["../escape.log"]}),
            lambda e: e.update({"artifacts": ["logs\\out.log"]}),
            lambda e: e.update({"artifacts": ["C:/secret.log"]}),
            lambda e: e.update({"artifacts": [".env"]}),
            lambda e: e.update({"artifacts": [".git/config"]}),
            lambda e: e.update({"artifacts": ["keys/server.pem"]}),
            lambda e: e.update({"artifacts": ["secrets/token"]}),
            lambda e: e.update({"artifacts": ["logs//x.log"]}),
            lambda e: e.update({"artifacts": ["logs/./x.log"]}),
            lambda e: e.update({"artifacts": ["logs/x.log", "logs/x.log"]}),
            lambda e: e.update({"task_id": "bad/task"}),
        ]
        for mutate in cases:
            evidence = self.evidence()
            mutate(evidence)
            with self.assertRaises(ValueError):
                task_gate.validate_evidence(evidence)

    def test_cli_task_validate_from_file_and_stdin(self):
        contract = self.full_contract()
        path = self.root / "task.json"
        path.write_text(json.dumps(contract, ensure_ascii=False), encoding="utf-8")
        from_file = self.run_cli("validate", str(path))
        self.assertEqual(from_file.returncode, 0, from_file.stderr)
        self.assertEqual(json.loads(from_file.stdout), task_gate.validate(contract))
        from_stdin = self.run_cli("validate", "-", stdin=json.dumps(contract, ensure_ascii=False))
        self.assertEqual(from_stdin.returncode, 0, from_stdin.stderr)
        parsed = json.loads(from_stdin.stdout)
        self.assertEqual(parsed["id"], "HN-042")
        self.assertEqual(parsed["goal"], contract["goal"])

    def test_cli_evidence_from_file_stdin_and_alias(self):
        evidence = self.evidence()
        path = self.root / "evidence.json"
        path.write_text(json.dumps(evidence), encoding="utf-8")
        from_file = self.run_cli("evidence", str(path))
        self.assertEqual(from_file.returncode, 0, from_file.stderr)
        self.assertEqual(json.loads(from_file.stdout), task_gate.validate_evidence(evidence))
        from_stdin = self.run_cli("evidence", "-", stdin=json.dumps(evidence))
        self.assertEqual(from_stdin.returncode, 0, from_stdin.stderr)
        self.assertEqual(json.loads(from_stdin.stdout), task_gate.validate_evidence(evidence))
        alias = self.run_cli("validate-evidence", "-", stdin=json.dumps(evidence))
        self.assertEqual(alias.returncode, 0, alias.stderr)
        self.assertEqual(json.loads(alias.stdout), task_gate.validate_evidence(evidence))

    def test_cli_invalid_fixtures_exit_1_and_bad_input_exit_2(self):
        contract = self.full_contract()
        contract["limits"]["attempts"] = 0
        invalid_task = self.run_cli("validate", "-", stdin=json.dumps(contract))
        self.assertEqual(invalid_task.returncode, 1)
        error = json.loads(invalid_task.stdout)
        self.assertFalse(error["ok"])
        self.assertIn("invalid attempts", error["error"])
        evidence = self.evidence()
        evidence["verdict"] = "unknown"
        invalid_evidence = self.run_cli("evidence", "-", stdin=json.dumps(evidence))
        self.assertEqual(invalid_evidence.returncode, 1)
        self.assertIn("invalid verdict", json.loads(invalid_evidence.stdout)["error"])
        bad_json = self.run_cli("validate", "-", stdin="{not json")
        self.assertEqual(bad_json.returncode, 2)
        missing = self.run_cli("evidence", str(self.root / "missing.json"))
        self.assertEqual(missing.returncode, 2)

    def test_cli_run_keeps_compact_contract_behavior(self):
        contract = self.contract()
        path = self.root / "compact.json"
        path.write_text(json.dumps(contract), encoding="utf-8")
        evidence = self.root / "gate.jsonl"
        result = self.run_cli("run", str(path), "--root", str(self.root),
                               "--evidence", str(evidence))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["gate"], "ok")
        self.assertTrue(evidence.exists())

    @unittest.skipUnless(os.name == "nt", "Windows console flags test")
    def test_run_tests_hides_console_window(self):
        contract = self.contract()
        completed = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(task_gate.subprocess, "run", return_value=completed) as runner:
            result = task_gate.run_tests(contract, self.root, self.root / "evidence.jsonl")
        self.assertEqual(result["gate"], "ok")
        kwargs = runner.call_args.kwargs
        self.assertTrue(kwargs.get("creationflags", 0) & subprocess.CREATE_NO_WINDOW)


if __name__ == "__main__":
    unittest.main()
