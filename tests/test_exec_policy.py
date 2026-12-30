import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import exec_policy


class ExecPolicyTests(unittest.TestCase):
    def test_validate_rejects_bad_argv_shell_and_escapes(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            for argv in ([], [""], ["x", 1], "python"):
                with self.assertRaises(ValueError):
                    exec_policy.validate(argv, root, [root])
            with self.assertRaises(ValueError):
                exec_policy.validate(["pwsh", "-c", "Write-Output 1"], root, [root])
            with self.assertRaises(ValueError):
                exec_policy.validate(["python", "tool.py", "user/file.txt"], root, [root])
            self.assertEqual(
                exec_policy.validate(["python", "tool.py", "--", "user/file.txt"], root, [root]),
                ["python", "tool.py", "--", "user/file.txt"])
            with self.assertRaises(ValueError):
                exec_policy.validate(["python", "--", "x.py"], root.parent, [root])
            with self.assertRaises(ValueError):
                exec_policy.validate(["python", "--", "x.py"], root / "missing", [root])

    def test_junction_cwd_is_rejected(self):
        if sys.platform != "win32":
            self.skipTest("NTFS junction test is Windows-only")
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            target = root / "target"
            target.mkdir()
            link = root / "link"
            made = subprocess.run(
                ["cmd", "/d", "/s", "/c", "mklink", "/J", str(link), str(target)],  # approval-scan: allow cmd-shell - NTFS junction fixture
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
            try:
                with self.assertRaises(ValueError):
                    exec_policy.validate(["python", "--", "x.py"], link, [root])
            finally:
                link.rmdir()

    def test_run_executes_without_shell_and_writes_audit(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            audit = root / "state" / "audit"
            result = exec_policy.run(
                [sys.executable, "-c", "print('ok')"], root, [root], audit_dir=audit)
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(result["stdout"], "ok\n")
            self.assertEqual(result["decision"], "policy-allow")
            files = list(audit.glob("commands-*.jsonl"))
            self.assertEqual(len(files), 1)
            record = json.loads(files[0].read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(record["exit_code"], 0)
            self.assertEqual(record["decision"], "policy-allow")
            self.assertNotIn("stdout", record)
            self.assertNotIn("stderr", record)

    def test_shell_requires_fresh_approval(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            with mock.patch.object(exec_policy.subprocess, "run") as runner:
                denied = exec_policy.run(["pwsh", "-c", "Write-Output 1"], root, [root],
                                          allow_shell=True)
                self.assertEqual(denied["decision"], "shell-denied")
                self.assertEqual(denied["exit_code"], None)
                pending = exec_policy.run(["pwsh", "-c", "Write-Output 1"], root, [root],
                                           allow_shell=True, approval_gate=lambda rid: 3,
                                           approval_id="req-1")
                self.assertEqual(pending["decision"], "approval-pending")
                runner.assert_not_called()
            with mock.patch.object(exec_policy.subprocess, "run") as runner:
                runner.return_value = mock.Mock(returncode=0, stdout="1\n", stderr="")
                allowed = exec_policy.run(["pwsh", "-c", "Write-Output 1"], root, [root],
                                           allow_shell=True, approval_gate=lambda rid: 0,
                                           approval_id="req-1")
                self.assertEqual(allowed["decision"], "shell-approved")
                self.assertEqual(runner.call_args.kwargs["shell"], False)
                runner.assert_called_once()

    def test_default_audit_dir_writes_to_root(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            result = exec_policy.run([sys.executable, "-c", "print('ok')"], root, [root])
            self.assertEqual(result["exit_code"], 0)
            files = list((root / "state" / "audit").glob("commands-*.jsonl"))
            self.assertEqual(len(files), 1)
            record = json.loads(files[0].read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(record["decision"], "policy-allow")
            self.assertNotIn("stdout", record)

    def test_policy_ask_uses_approval_gate_once(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            gate = exec_policy._load_gate(root / "gate")
            gate.init()
            rid = gate.request("exec", "python")
            with mock.patch.object(exec_policy.subprocess, "run") as runner:
                pending = exec_policy.run([sys.executable, "-c", "print('ok')"], root, [root],
                                           approval_gate=gate, approval_id=rid)
                self.assertEqual(pending["decision"], "approval-pending")
                self.assertEqual(pending["exit_code"], None)
                runner.assert_not_called()
            unavailable = exec_policy.run([sys.executable, "-c", "print('ok')"], root, [root],
                                           approval_gate=gate)
            self.assertEqual(unavailable["decision"], "unavailable")
            self.assertEqual(unavailable["exit_code"], None)
            gate.decide(rid, "allowed-once", by="owner")
            allowed = exec_policy.run([sys.executable, "-c", "print('ok')"], root, [root],
                                       approval_gate=gate, approval_id=rid)
            self.assertEqual(allowed["decision"], "policy-approved")
            self.assertEqual(allowed["exit_code"], 0)
            again = exec_policy.run([sys.executable, "-c", "print('ok')"], root, [root],
                                     approval_gate=gate, approval_id=rid)
            self.assertEqual(again["decision"], "approval-denied")
            self.assertEqual(again["exit_code"], None)

    def test_policy_deny_and_rejected_do_not_execute(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            gate = exec_policy._load_gate(root / "gate")
            gate.init()
            (root / "gate" / "policy.json").write_text('{"default":"deny","rules":[]}', encoding="utf-8")
            denied = exec_policy.run([sys.executable, "-c", "print('ok')"], root, [root],
                                      approval_gate=gate)
            self.assertEqual(denied["decision"], "policy-denied")
            self.assertEqual(denied["exit_code"], None)
            (root / "gate" / "policy.json").write_text('{"default":"ask","rules":[]}', encoding="utf-8")
            rid = gate.request("exec", "python")
            gate.decide(rid, "rejected", by="owner")
            rejected = exec_policy.run([sys.executable, "-c", "print('ok')"], root, [root],
                                        approval_gate=gate, approval_id=rid)
            self.assertEqual(rejected["decision"], "approval-denied")
            self.assertEqual(rejected["exit_code"], None)

    def test_unknown_option_and_parent_junction(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            with self.assertRaises(ValueError):
                exec_policy.validate(["python", "--unknown"], root, [root])
            self.assertEqual(
                exec_policy.validate(["python", "--unknown"], root, [root],
                                      allowed_options={"--unknown"}),
                ["python", "--unknown"])
        if sys.platform != "win32":
            return
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            target = root / "target"
            (target / "sub").mkdir(parents=True)
            link = root / "link"
            made = subprocess.run(
                ["cmd", "/d", "/s", "/c", "mklink", "/J", str(link), str(target)],  # approval-scan: allow cmd-shell - NTFS junction fixture
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
            try:
                with self.assertRaises(ValueError):
                    exec_policy.validate(["python", "--", "x.py"], link / "sub", [root])
            finally:
                link.rmdir()

    def test_cli_exit_codes(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            ok = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(ROOT / "tools" / "exec_policy.py"),
                 "run", "--cwd", str(root), "--root", str(root), "--",
                 sys.executable, "-c", "print('hi')"],
                capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertIn("hi", ok.stdout)
            bad = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(ROOT / "tools" / "exec_policy.py"),
                 "run", "--cwd", str(root), "--root", str(root), "--",
                 "pwsh", "-c", "Write-Output 1"],
                capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(bad.returncode, 2)
            self.assertIn("shell wrapper requires explicit approval", bad.stderr)


if __name__ == "__main__":
    unittest.main()
