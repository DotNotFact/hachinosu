import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "loop_control.py"
sys.path.insert(0, str(ROOT / "tools"))
import loop_control

H1 = "1" * 64
H2 = "2" * 64
H3 = "3" * 64
H4 = "4" * 64


def queued_record(**overrides):
    record = {
        "schema": 1,
        "ts": "2026-01-01T00:00:00Z",
        "previous_status": None,
        "status": "QUEUED",
        "attempt": 0,
        "commit": "",
        "diff_sha256": "",
        "failure_signature": "",
        "reason": "queued",
        "risk": "low",
        "accepted_by": "",
        "changed_paths": [],
        "seconds": 0,
        "tokens": 0,
    }
    record.update(overrides)
    return record


class LoopControlTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "loop"

    def make(self, contract=None, directory=None):
        return loop_control.LoopControl(directory or self.dir, contract)

    def fresh_make(self, contract=None):
        directory = Path(tempfile.mkdtemp(dir=self.tmp.name)) / "loop"
        return loop_control.LoopControl(directory, contract)

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(TOOL), *args],
            capture_output=True, text=True, encoding="utf-8", check=False)

    def read_journal(self):
        text = (self.dir / "journal.jsonl").read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines()]

    def reach(self, control, target):
        if target == "QUEUED":
            control.init()
            return
        control.record("RUNNING", commit="c0")
        if target == "RUNNING":
            return
        control.record("VERIFYING", commit="c0")
        if target == "VERIFYING":
            return
        if target == "REPAIR":
            control.record("REPAIR", commit="c0", diff_sha256=H1,
                            failure_signature="sig-0")
            return
        if target == "PASSED":
            control.record("PASSED", commit="c0", diff_sha256=H1)
            return
        if target == "ACCEPTED":
            control.record("PASSED", commit="c0", diff_sha256=H1)
            control.record("ACCEPTED", commit="c0")
            return
        if target in ("BLOCKED", "REJECTED", "ERROR"):
            control.record(target, reason=f"manual {target.lower()}")
            return
        raise AssertionError(f"unreachable target: {target}")

    def fail_attempt(self, control, diff, signature, commit="c1"):
        return control.record(
            "REPAIR", commit=commit, diff_sha256=diff,
            failure_signature=signature, reason=f"fail {signature}")


class LoopControlStateMachineTests(LoopControlTestCase):
    def test_closed_state_set_and_transition_matrix(self):
        self.assertEqual(set(loop_control.STATES), {
            "QUEUED", "RUNNING", "VERIFYING", "PASSED", "ACCEPTED",
            "REPAIR", "BLOCKED", "REJECTED", "ERROR",
        })
        self.assertEqual(set(loop_control.TRANSITIONS), set(loop_control.STATES))
        for source, targets in loop_control.TRANSITIONS.items():
            for target in targets:
                self.assertIn(target, loop_control.STATES)
        self.assertEqual(
            set(loop_control.TRANSITIONS["QUEUED"]), {"RUNNING"})
        self.assertEqual(
            set(loop_control.TRANSITIONS["RUNNING"]),
            {"VERIFYING", "BLOCKED", "REJECTED", "ERROR"})
        self.assertEqual(
            set(loop_control.TRANSITIONS["VERIFYING"]),
            {"PASSED", "REPAIR", "BLOCKED", "REJECTED", "ERROR"})
        self.assertEqual(
            set(loop_control.TRANSITIONS["PASSED"]), {"ACCEPTED"})
        self.assertEqual(
            set(loop_control.TRANSITIONS["REPAIR"]), {"VERIFYING"})
        for terminal in loop_control.TERMINAL_STATES:
            self.assertEqual(loop_control.TRANSITIONS[terminal], ())

    def test_all_allowed_transitions_are_recorded(self):
        allowed_count = 0
        for source in loop_control.STATES:
            for target in loop_control.TRANSITIONS[source]:
                allowed_count += 1
                with self.subTest(source=source, target=target):
                    control = self.fresh_make()
                    self.reach(control, source)
                    result = control.record(
                        target, commit="c1", reason=f"{source}->{target}")
                    self.assertEqual(result["status"], target)
                    self.assertEqual(result["last"]["status"], target)
        self.assertEqual(allowed_count, 12)

    def test_forbidden_transitions_are_refused(self):
        for source in loop_control.STATES:
            for target in loop_control.STATES:
                if target in loop_control.TRANSITIONS[source]:
                    continue
                with self.subTest(source=source, target=target):
                    control = self.fresh_make()
                    if source != "QUEUED":
                        self.reach(control, source)
                        before = control.history()
                    else:
                        before = []
                    with self.assertRaises(
                            (loop_control.TransitionRefused,
                             loop_control.LoopControlError)):
                        control.record(target)
                    if source != "QUEUED":
                        self.assertEqual(control.history(), before)
                    else:
                        self.assertFalse(control.journal_path.exists())

    def test_record_queued_is_rejected(self):
        control = self.make()
        with self.assertRaises(loop_control.LoopControlError):
            control.record("QUEUED")
        self.assertFalse(control.journal_path.exists())

    def test_unknown_status_is_rejected(self):
        control = self.make()
        with self.assertRaises(loop_control.LoopControlError):
            control.record("DONE")

    def test_record_shape_and_previous_status_chain(self):
        control = self.make()
        control.init()
        control.record("RUNNING", commit="a1")
        control.record("VERIFYING", commit="a1")
        self.fail_attempt(control, H1, "sig-1", commit="a1")
        control.record("VERIFYING", commit="a2")
        control.record("PASSED", commit="a2", diff_sha256=H2)
        control.record("ACCEPTED", commit="a2", accepted_by="Owner")
        records = self.read_journal()
        self.assertEqual([rec["status"] for rec in records], [
            "QUEUED", "RUNNING", "VERIFYING", "REPAIR", "VERIFYING",
            "PASSED", "ACCEPTED",
        ])
        for index, rec in enumerate(records):
            for field in loop_control.REQUIRED_FIELDS:
                self.assertIn(field, rec)
            expected_previous = None if index == 0 else records[index - 1]["status"]
            self.assertEqual(rec["previous_status"], expected_previous)
            self.assertIsInstance(rec["ts"], str)
            self.assertTrue(rec["ts"])
        self.assertEqual(records[3]["diff_sha256"], H1)
        self.assertEqual(records[3]["failure_signature"], "sig-1")
        self.assertEqual(records[5]["diff_sha256"], H2)
        self.assertEqual(records[6]["accepted_by"], "Owner")

    def test_attempt_numbers_increase_on_run_and_repair(self):
        control = self.make()
        control.record("RUNNING")
        control.record("VERIFYING")
        self.fail_attempt(control, H1, "sig-1")
        control.record("VERIFYING")
        self.fail_attempt(control, H2, "sig-2")
        control.record("VERIFYING")
        result = self.fail_attempt(control, H3, "sig-3")
        attempts = [(rec["status"], rec["attempt"]) for rec in self.read_journal()]
        self.assertEqual(attempts, [
            ("QUEUED", 0), ("RUNNING", 1), ("VERIFYING", 1),
            ("REPAIR", 1), ("VERIFYING", 2), ("REPAIR", 2),
            ("VERIFYING", 3), ("BLOCKED", 3),
        ])
        self.assertEqual(result["status"], "BLOCKED")


class LoopControlStopRuleTests(LoopControlTestCase):
    def test_third_failure_blocks(self):
        control = self.make()
        control.record("RUNNING")
        control.record("VERIFYING")
        first = self.fail_attempt(control, H1, "sig-1")
        self.assertEqual(first["status"], "REPAIR")
        control.record("VERIFYING")
        second = self.fail_attempt(control, H2, "sig-2")
        self.assertEqual(second["status"], "REPAIR")
        control.record("VERIFYING")
        third = self.fail_attempt(control, H3, "sig-3")
        self.assertEqual(third["status"], "BLOCKED")
        self.assertEqual(third["attempt"], 3)
        self.assertIn("attempts_exhausted", third["last"]["reason"])
        self.assertIn("3/3", third["last"]["reason"])
        self.assertTrue(third["halted"])
        self.assertTrue(third["terminal"])

    def test_same_failure_signature_twice_blocks(self):
        control = self.make()
        control.record("RUNNING")
        control.record("VERIFYING")
        first = self.fail_attempt(control, H1, "same-signature")
        self.assertEqual(first["status"], "REPAIR")
        control.record("VERIFYING")
        second = self.fail_attempt(control, H2, "same-signature")
        self.assertEqual(second["status"], "BLOCKED")
        self.assertIn("repeated_failure_signature",
                      second["last"]["reason"])
        self.assertIn("same-signature", second["last"]["reason"])

    def test_different_failure_signatures_do_not_trigger_signature_rule(self):
        control = self.make()
        control.record("RUNNING")
        control.record("VERIFYING")
        self.assertEqual(
            self.fail_attempt(control, H1, "sig-1")["status"], "REPAIR")
        control.record("VERIFYING")
        result = self.fail_attempt(control, H2, "sig-2")
        self.assertEqual(result["status"], "REPAIR")

    def test_empty_failure_signature_does_not_trigger_signature_rule(self):
        control = self.make()
        control.record("RUNNING")
        control.record("VERIFYING")
        self.assertEqual(
            self.fail_attempt(control, H1, "")["status"], "REPAIR")
        control.record("VERIFYING")
        result = self.fail_attempt(control, H2, "")
        self.assertEqual(result["status"], "REPAIR")

    def test_same_signature_with_gap_of_different_signature_resets_streak(self):
        control = self.make()
        control.record("RUNNING")
        control.record("VERIFYING")
        self.assertEqual(
            self.fail_attempt(control, H1, "sig-a")["status"], "REPAIR")
        control.record("VERIFYING")
        self.assertEqual(
            self.fail_attempt(control, H2, "sig-b")["status"], "REPAIR")
        control.record("VERIFYING")
        result = self.fail_attempt(control, H3, "sig-b")
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIn("repeated_failure_signature",
                      result["last"]["reason"])

    def test_repeated_diff_sha256_blocks(self):
        control = self.make()
        control.record("RUNNING")
        control.record("VERIFYING")
        first = self.fail_attempt(control, H1, "sig-1")
        self.assertEqual(first["status"], "REPAIR")
        control.record("VERIFYING")
        second = self.fail_attempt(control, H1, "sig-2")
        self.assertEqual(second["status"], "BLOCKED")
        self.assertIn("repeated_diff_sha256", second["last"]["reason"])
        self.assertIn(H1, second["last"]["reason"])

    def test_empty_diff_sha256_does_not_trigger_repeat_rule(self):
        control = self.make()
        control.record("RUNNING")
        control.record("VERIFYING")
        self.assertEqual(
            self.fail_attempt(control, "", "sig-1")["status"], "REPAIR")
        control.record("VERIFYING")
        result = self.fail_attempt(control, "", "sig-2")
        self.assertEqual(result["status"], "REPAIR")

    def test_repeated_diff_sha256_on_passed_verification_blocks(self):
        control = self.make()
        control.record("RUNNING")
        control.record("VERIFYING")
        first = self.fail_attempt(control, H1, "sig-1")
        self.assertEqual(first["status"], "REPAIR")
        control.record("VERIFYING")
        result = control.record("PASSED", diff_sha256=H1)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIn("repeated_diff_sha256", result["last"]["reason"])

    def test_time_limit_blocks(self):
        control = self.make({"max_seconds": 10})
        control.record("RUNNING", seconds=4)
        result = control.record("VERIFYING", seconds=7)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIn("time_limit_exceeded", result["last"]["reason"])
        self.assertIn("11.0", result["last"]["reason"])

    def test_token_limit_blocks(self):
        control = self.make({"max_tokens": 100})
        control.record("RUNNING", tokens=60)
        result = control.record("VERIFYING", tokens=60)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIn("token_limit_exceeded", result["last"]["reason"])
        self.assertIn("120", result["last"]["reason"])

    def test_time_limit_allows_exact_budget(self):
        control = self.make({"max_seconds": 10})
        control.record("RUNNING", seconds=5)
        result = control.record("VERIFYING", seconds=5)
        self.assertEqual(result["status"], "VERIFYING")

    def test_protected_path_change_rejects_for_rollback(self):
        contract = {"protected_paths": ["AGENTS.md", "rules", "*.key"]}
        control = self.make(contract)
        control.record("RUNNING")
        control.record("VERIFYING")
        result = control.record(
            "PASSED", diff_sha256=H1, changed_paths=["AGENTS.md"])
        self.assertEqual(result["status"], "REJECTED")
        self.assertTrue(result["rollback_required"])
        self.assertIn("protected_path_violation", result["last"]["reason"])
        self.assertIn("AGENTS.md", result["last"]["reason"])

        control = self.fresh_make(contract)
        control.record("RUNNING")
        control.record("VERIFYING")
        result = control.record(
            "PASSED", diff_sha256=H1, changed_paths=["rules/bash.md"])
        self.assertEqual(result["status"], "REJECTED")
        self.assertIn("rules", result["last"]["reason"])

        control = self.fresh_make(contract)
        control.record("RUNNING")
        control.record("VERIFYING")
        result = control.record(
            "PASSED", diff_sha256=H1, changed_paths=["certs/server.key"])
        self.assertEqual(result["status"], "REJECTED")
        self.assertIn("*.key", result["last"]["reason"])

    def test_allowed_path_does_not_trigger_policy(self):
        control = self.make({"protected_paths": ["AGENTS.md", "rules"]})
        control.record("RUNNING")
        control.record("VERIFYING")
        result = control.record(
            "PASSED", diff_sha256=H1, changed_paths=["tools/loop_control.py"])
        self.assertEqual(result["status"], "PASSED")

    def test_protected_path_on_running_transition_rejects(self):
        control = self.make({"protected_paths": ["rules"]})
        result = control.record(
            "RUNNING", changed_paths=["rules/approvals.md"])
        self.assertEqual(result["status"], "REJECTED")
        self.assertIn("protected_path_violation", result["last"]["reason"])

    def test_infra_error_becomes_error_and_is_not_a_failure(self):
        control = self.make()
        control.record("RUNNING")
        control.record("VERIFYING")
        result = control.record(
            "ERROR", reason="network unavailable after retry")
        self.assertEqual(result["status"], "ERROR")
        self.assertEqual(result["last"]["failure_signature"], "")
        self.assertEqual(result["last"]["attempt"], 1)
        self.assertEqual(result["last"]["reason"],
                         "network unavailable after retry")
        self.assertTrue(result["halted"])

    def test_infra_error_from_running(self):
        control = self.make()
        control.record("RUNNING")
        result = control.record("ERROR", reason="missing tool after retry")
        self.assertEqual(result["status"], "ERROR")
        self.assertEqual(result["last"]["attempt"], 1)

    def test_low_risk_accept_without_human(self):
        control = self.make({"risk": "low"})
        control.record("RUNNING")
        control.record("VERIFYING")
        control.record("PASSED", diff_sha256=H1)
        result = control.record("ACCEPTED")
        self.assertEqual(result["status"], "ACCEPTED")

    def test_high_risk_accept_requires_human(self):
        control = self.make({"risk": "high"})
        control.record("RUNNING")
        control.record("VERIFYING")
        control.record("PASSED", diff_sha256=H1)
        before = control.history()
        with self.assertRaises(loop_control.TransitionRefused) as ctx:
            control.record("ACCEPTED")
        self.assertIn("requires human accepted_by", str(ctx.exception))
        self.assertEqual(control.history(), before)
        self.assertEqual(control.status()["status"], "PASSED")
        for actor in ("agent", "AUTO", "model", "loop"):
            with self.assertRaises(loop_control.TransitionRefused):
                control.record("ACCEPTED", accepted_by=actor)
            self.assertEqual(control.status()["status"], "PASSED")
        result = control.record("ACCEPTED", accepted_by="owner")
        self.assertEqual(result["status"], "ACCEPTED")
        self.assertEqual(result["last"]["accepted_by"], "owner")

    def test_critical_risk_accept_requires_human(self):
        for contract in ({"risk": "critical"}, {"risk": "HIGH"}):
            control = self.fresh_make(contract)
            control.record("RUNNING")
            control.record("VERIFYING")
            control.record("PASSED", diff_sha256=H1)
            with self.assertRaises(loop_control.TransitionRefused):
                control.record("ACCEPTED")
            result = control.record("ACCEPTED", accepted_by="Human Reviewer")
            self.assertEqual(result["status"], "ACCEPTED")


class LoopControlPersistenceTests(LoopControlTestCase):
    def test_init_is_idempotent(self):
        control = self.make()
        first = control.init()
        self.assertEqual(first["status"], "QUEUED")
        self.assertEqual(first["records"], 1)
        second = control.init()
        self.assertEqual(second["status"], "QUEUED")
        self.assertEqual(second["records"], 1)
        self.assertEqual(len(self.read_journal()), 1)

    def test_journal_is_append_only(self):
        control = self.make()
        control.init()
        previous = control.journal_path.read_bytes()
        for args in (
            ("RUNNING",),
            ("VERIFYING",),
        ):
            control.record(args[0])
            current = control.journal_path.read_bytes()
            self.assertTrue(current.startswith(previous))
            self.assertGreater(len(current), len(previous))
            previous = current
        self.assertEqual(len(self.read_journal()), 3)

    def test_resume_after_kill_continues_same_state(self):
        control = self.make()
        control.init()
        control.record("RUNNING", commit="c1")
        control.record("VERIFYING", commit="c1")
        stale_snapshot = control.state_path.read_bytes()
        self.fail_attempt(control, H1, "sig-1", commit="c1")
        control.state_path.write_bytes(stale_snapshot)
        self.assertEqual(
            json.loads(control.state_path.read_text(encoding="utf-8"))["status"],
            "VERIFYING")

        resumed_control = self.make()
        result = resumed_control.resume()
        self.assertEqual(result["status"], "REPAIR")
        self.assertEqual(result["attempt"], 1)
        self.assertEqual(result["records"], 4)
        self.assertTrue(result["resumed"])
        self.assertTrue(result["snapshot_repaired"])
        snapshot = json.loads(
            resumed_control.state_path.read_text(encoding="utf-8"))
        self.assertEqual(snapshot["status"], "REPAIR")
        self.assertEqual(snapshot["records"], 4)

        resumed_control.record("VERIFYING", commit="c2")
        resumed_control.record("PASSED", commit="c2", diff_sha256=H2)
        final = resumed_control.record("ACCEPTED", commit="c2",
                                        accepted_by="Owner")
        self.assertEqual(final["status"], "ACCEPTED")
        self.assertEqual(len(self.read_journal()), 7)

    def test_resume_recreates_missing_snapshot(self):
        control = self.make()
        control.init()
        control.record("RUNNING")
        control.state_path.unlink()
        result = self.make().resume()
        self.assertEqual(result["status"], "RUNNING")
        self.assertTrue(result["snapshot_repaired"])
        self.assertTrue(control.state_path.is_file())

    def test_resume_without_journal_fails_closed(self):
        with self.assertRaises(loop_control.JournalError):
            self.make().resume()
        with self.assertRaises(loop_control.JournalError):
            self.make().status()

    def test_state_snapshot_is_atomic_without_temp_leftovers(self):
        control = self.make()
        control.init()
        control.record("RUNNING")
        control.record("VERIFYING")
        snapshot = json.loads(control.state_path.read_text(encoding="utf-8"))
        self.assertEqual(snapshot["status"], "VERIFYING")
        self.assertEqual(snapshot["records"], 3)
        self.assertEqual(snapshot["last"]["status"], "VERIFYING")
        leftovers = list(self.dir.glob("*.tmp"))
        self.assertEqual(leftovers, [])

    def test_record_on_fresh_dir_initializes_and_transitions(self):
        result = self.make().record("RUNNING", commit="c1")
        self.assertEqual(result["status"], "RUNNING")
        self.assertEqual(len(self.read_journal()), 2)
        self.assertEqual(
            [rec["status"] for rec in self.read_journal()],
            ["QUEUED", "RUNNING"])

    def test_history_returns_all_records(self):
        control = self.make()
        control.record("RUNNING")
        control.record("VERIFYING")
        records = control.history()
        self.assertEqual(len(records), 3)
        self.assertEqual([rec["status"] for rec in records],
                         ["QUEUED", "RUNNING", "VERIFYING"])

    def write_broken_journal(self, content):
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self.dir / "journal.jsonl"
        path.write_text(content, encoding="utf-8")
        return path.read_bytes()

    def corrupt_cases(self):
        valid_lines = [
            json.dumps(queued_record()),
            json.dumps(queued_record(
                previous_status="QUEUED", status="RUNNING", attempt=1)),
            json.dumps(queued_record(
                previous_status="RUNNING", status="VERIFYING", attempt=1)),
            json.dumps(queued_record(
                previous_status="VERIFYING", status="REPAIR", attempt=1)),
        ]
        missing_reason = queued_record()
        del missing_reason["reason"]
        return {
            "truncated": '{"schema":1,"status":"QUEUED"',
            "missing_reason": json.dumps(missing_reason) + "\n",
            "non_object": "[1, 2, 3]\n",
            "empty": "",
            "blank_line": "\n".join(valid_lines[:2]) + "\n\n",
            "unknown_status": json.dumps(
                queued_record(status="DONE")) + "\n",
            "bad_schema": json.dumps(
                queued_record(schema=2)) + "\n",
            "bad_diff_hash": json.dumps(
                queued_record(diff_sha256="zzz")) + "\n",
            "illegal_first_state": json.dumps(
                queued_record(status="PASSED", attempt=1)) + "\n",
            "bad_initial_attempt": json.dumps(
                queued_record(attempt=1)) + "\n",
            "illegal_transition": valid_lines[0] + "\n" + json.dumps(
                queued_record(previous_status="QUEUED", status="PASSED",
                               attempt=1)) + "\n",
            "bad_attempt_jump": "\n".join(valid_lines + [json.dumps(
                queued_record(previous_status="REPAIR", status="VERIFYING",
                               attempt=1))]) + "\n",
            "previous_status_mismatch": valid_lines[0] + "\n" + json.dumps(
                queued_record(previous_status="RUNNING", status="VERIFYING",
                               attempt=1)) + "\n",
            "terminal_then_more": valid_lines[0] + "\n" + json.dumps(
                queued_record(previous_status="QUEUED", status="RUNNING",
                               attempt=1)) + "\n" + json.dumps(
                queued_record(previous_status="RUNNING", status="ERROR",
                               attempt=1)) + "\n" + json.dumps(
                queued_record(previous_status="ERROR", status="RUNNING",
                               attempt=1)) + "\n",
        }

    def test_corrupt_journal_fails_closed_on_read_and_write(self):
        for name, content in self.corrupt_cases().items():
            with self.subTest(case=name):
                self.setUp()
                raw = self.write_broken_journal(content)
                control = self.make()
                with self.assertRaises(loop_control.JournalError):
                    control.status()
                with self.assertRaises(loop_control.JournalError):
                    control.resume()
                with self.assertRaises(loop_control.JournalError):
                    control.record("RUNNING")
                self.assertEqual(control.journal_path.read_bytes(), raw)
                self.assertFalse(control.state_path.exists())

    def test_corrupt_state_snapshot_fails_closed(self):
        control = self.make()
        control.init()
        control.record("RUNNING")
        control.state_path.write_text("not json", encoding="utf-8")
        with self.assertRaises(loop_control.JournalError):
            control.status()
        with self.assertRaises(loop_control.JournalError):
            control.resume()
        with self.assertRaises(loop_control.JournalError):
            control.record("VERIFYING")

    def test_state_snapshot_wrong_schema_fails_closed(self):
        control = self.make()
        control.init()
        control.state_path.write_text(
            json.dumps({"schema": 2, "status": "QUEUED", "records": 1}),
            encoding="utf-8")
        with self.assertRaises(loop_control.JournalError):
            control.resume()


class LoopControlContractTests(LoopControlTestCase):
    def test_default_contract(self):
        contract = loop_control.normalize_contract()
        self.assertEqual(contract, loop_control.DEFAULT_CONTRACT)
        self.assertEqual(contract["max_attempts"], 3)
        self.assertEqual(contract["max_same_failure_signature"], 2)
        self.assertEqual(contract["max_diff_repeats"], 1)
        self.assertIsNone(contract["max_seconds"])
        self.assertIsNone(contract["max_tokens"])
        self.assertEqual(contract["protected_paths"], [])

    def test_contract_limits_alias(self):
        contract = loop_control.normalize_contract({
            "risk": "HIGH",
            "limits": {"attempts": 5, "wall_s": 60, "tokens": 500},
            "protected_paths": ["AGENTS.md", "rules", "rules"],
        })
        self.assertEqual(contract["risk"], "high")
        self.assertEqual(contract["max_attempts"], 5)
        self.assertEqual(contract["max_seconds"], 60)
        self.assertEqual(contract["max_tokens"], 500)
        self.assertEqual(contract["protected_paths"], ["AGENTS.md", "rules"])

    def test_invalid_contract_values(self):
        bad_contracts = [
            {"risk": "extreme"},
            {"risk": 5},
            {"max_attempts": 0},
            {"max_attempts": -1},
            {"max_attempts": True},
            {"max_attempts": "3"},
            {"max_same_failure_signature": 0},
            {"max_diff_repeats": 0},
            {"max_seconds": 0},
            {"max_seconds": -5},
            {"max_seconds": "10"},
            {"max_seconds": True},
            {"max_seconds": float("nan")},
            {"max_seconds": float("inf")},
            {"max_tokens": -1},
            {"max_tokens": "100"},
            {"max_tokens": True},
            {"protected_paths": ["../escape"]},
            {"protected_paths": ["/absolute"]},
            {"protected_paths": ["C:/windows"]},
            {"protected_paths": ["a\\b"]},
            {"protected_paths": ["rules/"]},
            {"protected_paths": ["a/../b"]},
            {"protected_paths": "AGENTS.md"},
            {"protected_paths": [123]},
            {"limits": {"attempts": 0}},
        ]
        for contract in bad_contracts:
            with self.subTest(contract=contract):
                with self.assertRaises(loop_control.ContractError):
                    loop_control.normalize_contract(contract)

    def test_non_dict_contract_rejected(self):
        with self.assertRaises(loop_control.ContractError):
            loop_control.normalize_contract(["not", "a", "dict"])

    def test_invalid_directory_rejected(self):
        for value in ("", "   ", None, 123):
            with self.subTest(value=value):
                with self.assertRaises(loop_control.LoopControlError):
                    loop_control.LoopControl(value)

    def test_invalid_record_inputs_rejected(self):
        control = self.make()
        control.init()
        bad_calls = [
            {"diff_sha256": "xyz"},
            {"diff_sha256": "A" * 63},
            {"diff_sha256": "g" * 64},
            {"diff_sha256": 123},
            {"seconds": -1},
            {"seconds": True},
            {"seconds": "1"},
            {"seconds": float("nan")},
            {"tokens": -1},
            {"tokens": True},
            {"tokens": 1.5},
            {"commit": "a\nb"},
            {"commit": 5},
            {"failure_signature": 5},
            {"reason": 5},
            {"reason": "x" * 2001},
            {"changed_paths": "AGENTS.md"},
            {"changed_paths": ["../escape"]},
            {"changed_paths": ["/absolute"]},
            {"changed_paths": ["a\\b"]},
            {"accepted_by": 5},
            {"accepted_by": "x" * 201},
        ]
        for kwargs in bad_calls:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(loop_control.LoopControlError):
                    control.record("RUNNING", **kwargs)
        self.assertEqual(len(control.history()), 1)

    def test_uppercase_diff_hash_is_normalized(self):
        control = self.make()
        control.record("RUNNING")
        control.record("VERIFYING")
        result = control.record("PASSED", diff_sha256="A" * 64)
        self.assertEqual(result["last"]["diff_sha256"], "a" * 64)


class LoopControlCliTests(LoopControlTestCase):
    def test_help_describes_commands_and_exit_codes(self):
        proc = self.run_cli("--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for word in ("init", "record", "status", "resume", "Exit codes",
                      "BLOCKED", "REJECTED", "ERROR", "--json"):
            self.assertIn(word, proc.stdout)
        record_help = self.run_cli("record", "--help")
        self.assertEqual(record_help.returncode, 0, record_help.stderr)
        for option in ("--status", "--diff-sha256", "--failure-signature",
                        "--changed-path", "--accepted-by", "--json"):
            self.assertIn(option, record_help.stdout)

    def test_cli_full_success_cycle(self):
        proc = self.run_cli("init", str(self.dir), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["status"], "QUEUED")

        proc = self.run_cli("record", str(self.dir), "--status", "RUNNING",
                             "--commit", "abc", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["status"], "RUNNING")

        proc = self.run_cli("record", str(self.dir), "--status", "VERIFYING",
                             "--commit", "abc", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)

        proc = self.run_cli("record", str(self.dir), "--status", "PASSED",
                             "--commit", "abc", "--diff-sha256", H1, "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["status"], "PASSED")

        proc = self.run_cli("record", str(self.dir), "--status", "ACCEPTED",
                             "--commit", "abc", "--accepted-by", "Owner",
                             "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["status"], "ACCEPTED")

        proc = self.run_cli("status", str(self.dir), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], "ACCEPTED")
        self.assertEqual(payload["records"], 5)

        proc = self.run_cli("resume", str(self.dir), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], "ACCEPTED")
        self.assertTrue(payload["resumed"])

    def test_cli_three_failures_exit_1(self):
        self.run_cli("init", str(self.dir), "--json")
        self.assertEqual(self.run_cli(
            "record", str(self.dir), "--status", "RUNNING", "--json").returncode, 0)
        self.assertEqual(self.run_cli(
            "record", str(self.dir), "--status", "VERIFYING", "--json").returncode, 0)
        for diff, signature in ((H1, "sig-1"), (H2, "sig-2")):
            proc = self.run_cli(
                "record", str(self.dir), "--status", "REPAIR",
                "--diff-sha256", diff, "--failure-signature", signature,
                "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["status"], "REPAIR")
            proc = self.run_cli(
                "record", str(self.dir), "--status", "VERIFYING", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = self.run_cli(
            "record", str(self.dir), "--status", "REPAIR",
            "--diff-sha256", H3, "--failure-signature", "sig-3", "--json")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], "BLOCKED")
        self.assertIn("attempts_exhausted", payload["last"]["reason"])

        follow_up = self.run_cli(
            "record", str(self.dir), "--status", "VERIFYING", "--json")
        self.assertEqual(follow_up.returncode, 1)
        self.assertFalse(json.loads(follow_up.stdout)["ok"])

        status = self.run_cli("status", str(self.dir), "--json")
        self.assertEqual(status.returncode, 1)
        self.assertEqual(json.loads(status.stdout)["status"], "BLOCKED")

        resume = self.run_cli("resume", str(self.dir), "--json")
        self.assertEqual(resume.returncode, 1)
        self.assertEqual(json.loads(resume.stdout)["status"], "BLOCKED")

    def test_cli_high_risk_accept_needs_human(self):
        base = ("--risk", "high")
        self.run_cli("init", str(self.dir), *base, "--json")
        self.run_cli("record", str(self.dir), "--status", "RUNNING",
                      *base, "--json")
        self.run_cli("record", str(self.dir), "--status", "VERIFYING",
                      *base, "--json")
        proc = self.run_cli(
            "record", str(self.dir), "--status", "PASSED",
            "--diff-sha256", H1, *base, "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        refused = self.run_cli(
            "record", str(self.dir), "--status", "ACCEPTED",
            *base, "--json")
        self.assertEqual(refused.returncode, 1)
        payload = json.loads(refused.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["kind"], "refused")
        self.assertIn("requires human accepted_by", payload["error"])

        refused_actor = self.run_cli(
            "record", str(self.dir), "--status", "ACCEPTED",
            "--accepted-by", "agent", *base, "--json")
        self.assertEqual(refused_actor.returncode, 1)

        status = self.run_cli("status", str(self.dir), *base, "--json")
        self.assertEqual(status.returncode, 0)
        self.assertEqual(json.loads(status.stdout)["status"], "PASSED")

        accepted = self.run_cli(
            "record", str(self.dir), "--status", "ACCEPTED",
            "--accepted-by", "Owner", *base, "--json")
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(json.loads(accepted.stdout)["status"], "ACCEPTED")

    def test_cli_protected_path_rejected(self):
        self.run_cli("init", str(self.dir), "--protected-path", "AGENTS.md",
                      "--json")
        self.run_cli("record", str(self.dir), "--status", "RUNNING",
                      "--protected-path", "AGENTS.md", "--json")
        self.run_cli("record", str(self.dir), "--status", "VERIFYING",
                      "--protected-path", "AGENTS.md", "--json")
        proc = self.run_cli(
            "record", str(self.dir), "--status", "PASSED",
            "--diff-sha256", H1, "--changed-path", "AGENTS.md",
            "--protected-path", "AGENTS.md", "--json")
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], "REJECTED")
        self.assertTrue(payload["rollback_required"])
        self.assertIn("protected_path_violation", payload["last"]["reason"])

    def test_cli_infra_error_exit_1(self):
        self.run_cli("init", str(self.dir), "--json")
        self.run_cli("record", str(self.dir), "--status", "RUNNING", "--json")
        self.run_cli("record", str(self.dir), "--status", "VERIFYING", "--json")
        proc = self.run_cli(
            "record", str(self.dir), "--status", "ERROR",
            "--reason", "network unavailable after retry", "--json")
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], "ERROR")
        self.assertEqual(payload["last"]["failure_signature"], "")

    def test_cli_corrupt_journal_exit_2(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        journal = self.dir / "journal.jsonl"
        journal.write_text('{"schema":1,"status":"QUEUED"', encoding="utf-8")
        raw = journal.read_bytes()
        for args in (
            ("status", str(self.dir), "--json"),
            ("resume", str(self.dir), "--json"),
            ("record", str(self.dir), "--status", "RUNNING", "--json"),
        ):
            with self.subTest(args=args):
                proc = self.run_cli(*args)
                self.assertEqual(proc.returncode, 2)
                payload = json.loads(proc.stdout)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["kind"], "error")
        self.assertEqual(journal.read_bytes(), raw)
        plain = self.run_cli("status", str(self.dir))
        self.assertEqual(plain.returncode, 2)
        self.assertIn("loop-control failed", plain.stderr)

    def test_cli_missing_journal_exit_2(self):
        proc = self.run_cli("status", str(self.dir), "--json")
        self.assertEqual(proc.returncode, 2)
        self.assertFalse(json.loads(proc.stdout)["ok"])
        proc = self.run_cli("resume", str(self.dir), "--json")
        self.assertEqual(proc.returncode, 2)

    def test_cli_illegal_transition_exit_1_without_write(self):
        self.run_cli("init", str(self.dir), "--json")
        before = (self.dir / "journal.jsonl").read_bytes()
        proc = self.run_cli("record", str(self.dir), "--status", "PASSED",
                             "--json")
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["kind"], "refused")
        self.assertIn("illegal transition", payload["error"])
        self.assertEqual((self.dir / "journal.jsonl").read_bytes(), before)

    def test_cli_record_queued_exit_2(self):
        proc = self.run_cli("record", str(self.dir), "--status", "QUEUED",
                             "--json")
        self.assertEqual(proc.returncode, 2)
        self.assertFalse(json.loads(proc.stdout)["ok"])
        self.assertFalse((self.dir / "journal.jsonl").exists())

    def test_cli_invalid_contract_exit_2(self):
        missing = self.dir.parent / "missing-contract.json"
        proc = self.run_cli("init", str(self.dir), "--contract", str(missing),
                             "--json")
        self.assertEqual(proc.returncode, 2)

        bad_json = self.dir.parent / "bad-contract.json"
        bad_json.write_text("{not json", encoding="utf-8")
        proc = self.run_cli("init", str(self.dir), "--contract", str(bad_json),
                             "--json")
        self.assertEqual(proc.returncode, 2)

        bad_risk = self.dir.parent / "bad-risk.json"
        bad_risk.write_text(json.dumps({"risk": "extreme"}),
                             encoding="utf-8")
        proc = self.run_cli("init", str(self.dir), "--contract", str(bad_risk),
                             "--json")
        self.assertEqual(proc.returncode, 2)

        proc = self.run_cli("init", str(self.dir), "--max-attempts", "0",
                             "--json")
        self.assertEqual(proc.returncode, 2)
        self.assertFalse((self.dir / "journal.jsonl").exists())

    def test_cli_contract_file_and_time_limit(self):
        contract_path = self.dir.parent / "contract.json"
        contract_path.parent.mkdir(parents=True, exist_ok=True)
        contract_path.write_text(json.dumps({
            "risk": "medium",
            "limits": {"attempts": 3, "seconds": 10, "tokens": 1000},
            "protected_paths": ["rules"],
        }), encoding="utf-8")
        proc = self.run_cli("init", str(self.dir), "--contract",
                             str(contract_path), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["contract"]["max_seconds"], 10)
        self.assertEqual(payload["contract"]["max_tokens"], 1000)
        self.assertEqual(payload["contract"]["protected_paths"], ["rules"])
        self.assertEqual(self.run_cli(
            "record", str(self.dir), "--status", "RUNNING",
            "--contract", str(contract_path), "--seconds", "6",
            "--json").returncode, 0)
        proc = self.run_cli(
            "record", str(self.dir), "--status", "VERIFYING",
            "--contract", str(contract_path), "--seconds", "5", "--json")
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], "BLOCKED")
        self.assertIn("time_limit_exceeded", payload["last"]["reason"])

    def test_cli_human_readable_output(self):
        init = self.run_cli("init", str(self.dir))
        self.assertEqual(init.returncode, 0, init.stderr)
        self.assertIn("status: QUEUED", init.stdout)
        self.assertIn("attempt: 0", init.stdout)
        proc = self.run_cli("record", str(self.dir), "--status", "RUNNING")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("status: RUNNING", proc.stdout)
        self.assertIn("attempt: 1", proc.stdout)
        self.assertIn("records: 2", proc.stdout)

    def test_import_has_no_side_effects(self):
        with tempfile.TemporaryDirectory() as tmp:
            code = (
                "import sys; sys.path.insert(0, sys.argv[1]); "
                "import loop_control; print('imported', loop_control.SCHEMA_VERSION)"
            )
            proc = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", "-c", code,
                 str(ROOT / "tools")],
                cwd=tmp, capture_output=True, text=True, encoding="utf-8",
                check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "imported 1")
            self.assertEqual(list(Path(tmp).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
