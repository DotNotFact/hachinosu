import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "tools" / "approval-gate.py"
spec = importlib.util.spec_from_file_location("approval_gate", TOOL)
approval_gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(approval_gate)


class ApprovalGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "gate"
        self.gate = approval_gate.ApprovalGate(self.dir)
        self.gate.init()

    def tearDown(self):
        self.tmp.cleanup()

    def test_canonical_unicode_key_and_nested_dir(self):
        import hashlib
        blob = '{"action": "запись", "args": {"a": 1, "b": 2}, "target": "файл"}'
        self.assertEqual(approval_gate.request_key("запись", "файл", {"b": 2, "a": 1}),
                         hashlib.sha256(blob.encode()).hexdigest()[:16])
        nested = self.dir / "new" / "nested"
        gate = approval_gate.ApprovalGate(nested)
        gate.init()
        self.assertTrue(nested.is_dir())

    def test_invalid_policy_and_corrupt_events(self):
        (self.dir / approval_gate.POLICY).write_text('{"default":"other"}', encoding="utf-8")
        self.assertEqual(self.gate.resolve("write"), "deny")
        path = self.dir / approval_gate.EVENTS
        for event in ('{"op":"request"}', '{"id":"1","op":"other"}'):
            path.write_text(event, encoding="utf-8")
            with self.assertRaises(ValueError):
                self.gate.events()

    def set_policy(self, rules, default="ask"):
        (self.dir / "policy.json").write_text(
            json.dumps({"default": default, "rules": rules}), encoding="utf-8"
        )

    def test_default_is_ask_and_fail_closed(self):
        self.assertEqual(self.gate.resolve("delete"), "ask")
        rid = self.gate.request("delete", "x")
        self.assertEqual(self.gate.check(rid), 3)
        self.assertEqual(self.gate.check("unknown"), 4)

    def test_deny_wins_regardless_of_order(self):
        for rules in (
            [{"action": "delete", "decision": "allow"}, {"action": "delete", "decision": "deny"}],
            [{"action": "delete", "decision": "deny"}, {"action": "delete", "decision": "allow"}],
        ):
            self.set_policy(rules)
            self.assertEqual(self.gate.resolve("delete"), "deny")

    def test_ask_wins_over_allow(self):
        self.set_policy([{"action": "push", "decision": "allow"}, {"action": "push", "decision": "ask"}])
        self.assertEqual(self.gate.resolve("push"), "ask")

    def test_allowed_once_consumed_once(self):
        rid = self.gate.request("delete", "x")
        self.gate.decide(rid, "allowed-once", by="owner", reason="ok")
        self.assertEqual(self.gate.check(rid), 0)
        self.assertEqual(self.gate.check(rid), 4)

    def test_policy_change_revokes_approval(self):
        rid = self.gate.request("publish", "example")
        self.gate.decide(rid, "allowed-once")
        self.set_policy([{"action": "publish", "decision": "deny"}])
        self.assertEqual(self.gate.check(rid), 4)

    def test_corrupt_log_is_not_a_fresh_approval(self):
        rid = self.gate.request("publish", "example")
        self.gate.decide(rid, "allowed-once")
        with (self.dir / "events.jsonl").open("a", encoding="utf-8") as fh:
            fh.write('{"op":"consume"')
        with self.assertRaises(ValueError):
            self.gate.check(rid)

    def test_concurrent_consumers(self):
        rid = self.gate.request("publish", "example")
        self.gate.decide(rid, "allowed-once")
        commands = [subprocess.Popen([sys.executable, "-B", str(TOOL), str(self.dir),
                                      "check", "--id", rid], stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL) for _ in range(3)]
        self.assertEqual(sorted(p.wait(timeout=15) for p in commands), [0, 4, 4])

    def test_rejected_is_refusal(self):
        rid = self.gate.request("delete", "x")
        self.gate.decide(rid, "rejected", reason="нельзя")
        self.assertEqual(self.gate.check(rid), 4)
        record = self.gate.state()[rid]
        self.assertEqual(record["reason"], "нельзя")

    def test_request_is_idempotent(self):
        first = self.gate.request("delete", "x", {"a": 1})
        second = self.gate.request("delete", "x", {"a": 1})
        other = self.gate.request("delete", "x", {"a": 2})
        self.assertEqual(first, second)
        self.assertNotEqual(first, other)

    def test_cannot_decide_twice(self):
        rid = self.gate.request("delete", "x")
        self.gate.decide(rid, "rejected")
        with self.assertRaises(RuntimeError):
            self.gate.decide(rid, "allowed-once")

    def test_invalid_status_rejected(self):
        rid = self.gate.request("delete", "x")
        with self.assertRaises(ValueError):
            self.gate.decide(rid, "approved")

    def test_no_decision_means_no_allow(self):
        rid = self.gate.request("delete", "x")
        self.assertNotEqual(self.gate.check(rid), 0)

    def test_init_creates_policy_file(self):
        self.assertTrue((self.dir / "policy.json").exists())

    def test_custom_default_is_read(self):
        self.set_policy([], default="allow")
        self.assertEqual(self.gate.resolve("anything"), "allow")

    def test_request_after_consume_reopens_pending(self):
        rid = self.gate.request("delete", "x")
        self.gate.decide(rid, "allowed-once")
        self.assertEqual(self.gate.check(rid), 0)
        # A fresh request must not be approved by a delayed callback for the first.
        current = self.gate.request("delete", "x")
        self.assertNotEqual(current, rid)
        with self.assertRaises(RuntimeError):
            self.gate.decide(rid, "allowed-once")
        self.assertEqual(self.gate.check(rid), 4)
        self.assertEqual(self.gate.check(current), 3)

    def test_cancelled_is_refusal(self):
        rid = self.gate.request("delete", "x")
        self.gate.decide(rid, "cancelled")
        self.assertEqual(self.gate.check(rid), 4)

    def test_cli_invalid_status_exit_2(self):
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        rid = self.gate.request("delete", "x")
        result = subprocess.run(
            [sys.executable, str(TOOL), str(self.dir), "decide", "--id", rid, "--status", "approved"],
            capture_output=True, text=True, encoding="utf-8", env=env,
        )
        self.assertEqual(result.returncode, 2)

    def test_cli_roundtrip(self):
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        run = lambda *args: subprocess.run(
            [sys.executable, str(TOOL), str(self.dir), *args],
            capture_output=True, text=True, encoding="utf-8", env=env,
        )
        self.assertEqual(run("init").returncode, 0)
        requested = run("request", "--action", "delete", "--target", "запись")
        self.assertEqual(requested.returncode, 0)
        rid = json.loads(requested.stdout)["id"]
        listed = run("list")
        self.assertEqual(listed.returncode, 0)
        self.assertIn(rid, listed.stdout)
        self.assertIn("запись", listed.stdout)
        self.assertIn("запись", (self.dir / approval_gate.EVENTS).read_text(encoding="utf-8"))
        self.assertEqual(run("check", "--id", rid).returncode, 3)
        self.assertEqual(run("decide", "--id", rid, "--status", "allowed-once").returncode, 0)
        self.assertEqual(run("check", "--id", rid).returncode, 0)
        self.assertEqual(run("check", "--id", rid).returncode, 4)


if __name__ == "__main__":
    unittest.main()
