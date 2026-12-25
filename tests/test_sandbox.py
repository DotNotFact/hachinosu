import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import sandbox


class SandboxTests(unittest.TestCase):
    def test_docker_argv_is_hardened(self):
        with tempfile.TemporaryDirectory() as work:
            cwd = Path(work).resolve()
            args = sandbox.docker_argv(["python", "-c", "print(1)"], cwd, "python:3.12")
            self.assertEqual(args[:4], ["docker", "run", "--rm", "--network"])
            self.assertIn("none", args)
            self.assertIn("--read-only", args)
            self.assertIn("--cap-drop", args)
            self.assertIn("ALL", args)
            self.assertIn("no-new-privileges", args)
            self.assertIn(f"{cwd}:/workspace:rw", args)
            self.assertEqual(args[-3:], ["python:3.12", "python", "-c", "print(1)"][-3:])
            with_net = sandbox.docker_argv(["true"], cwd, "alpine", network=True)
            self.assertEqual(with_net[with_net.index("--network") + 1], "bridge")
            with self.assertRaises(ValueError):
                sandbox.docker_argv(["true"], cwd, "bad image")
            with self.assertRaises(ValueError):
                sandbox.docker_argv(["true"], cwd, "alpine", pids_limit=0)

    def test_unsafe_cwd_is_rejected(self):
        home = Path.home().resolve()
        with self.assertRaises(ValueError):
            sandbox.validate_cwd(home)
        with self.assertRaises(ValueError):
            sandbox.validate_cwd(home.parent)
        with tempfile.TemporaryDirectory() as work:
            cwd = Path(work).resolve()
            self.assertEqual(sandbox.validate_cwd(cwd), cwd)

    def test_unknown_or_none_backend_fails_closed(self):
        with tempfile.TemporaryDirectory() as work:
            cwd = Path(work).resolve()
            with self.assertRaises(ValueError):
                sandbox.run(["true"], cwd, "alpine", backend="none")
            with self.assertRaises(ValueError):
                sandbox.run(["true"], cwd, "alpine", backend="unknown")
            with mock.patch.object(sandbox, "docker_available", return_value=False), \
                    mock.patch.object(sandbox.subprocess, "run") as runner:
                with self.assertRaises(RuntimeError):
                    sandbox.run(["true"], cwd, "alpine")
                runner.assert_not_called()
            with mock.patch.object(sandbox.subprocess, "run") as runner:
                runner.return_value = subprocess.CompletedProcess(["x"], 0, "ok", "")
                proc = sandbox.run(["true"], cwd, "alpine", backend="none", unsafe_no_sandbox=True)
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(runner.call_args.kwargs["shell"], False)

    def test_wsl_argv_is_explicit_and_validated(self):
        with tempfile.TemporaryDirectory() as work:
            cwd = Path(work).resolve()
            args = sandbox.wsl_argv(["python", "-c", "print(1)"], cwd, "Ubuntu")
            self.assertEqual(args[:5], ["wsl.exe", "-d", "Ubuntu", "--cd", str(cwd)])
            self.assertEqual(args[5:], ["--", "python", "-c", "print(1)"])
            with self.assertRaises(ValueError):
                sandbox.wsl_argv(["true"], cwd, "bad distro")
            with self.assertRaises(ValueError):
                sandbox.wsl_argv(["true"], cwd, "-Ubuntu")
            with self.assertRaises(ValueError):
                sandbox.wsl_argv([], cwd, "Ubuntu")
            with self.assertRaises(ValueError):
                sandbox.wsl_argv(["true"], Path.home(), "Ubuntu")
            secret = cwd / ".ssh"
            secret.mkdir()
            with self.assertRaises(ValueError):
                sandbox.wsl_argv(["true"], secret, "Ubuntu")

    def test_wsl_availability_and_unavailable_fail_closed(self):
        with mock.patch.object(sandbox.sys, "platform", "linux"):
            self.assertFalse(sandbox.wsl_available())
        with mock.patch.object(sandbox.sys, "platform", "win32"), \
                mock.patch.object(sandbox.shutil, "which", return_value=None):
            self.assertFalse(sandbox.wsl_available())
        with mock.patch.object(sandbox.sys, "platform", "win32"), \
                mock.patch.object(sandbox.shutil, "which", return_value="wsl.exe"):
            self.assertTrue(sandbox.wsl_available())
        with tempfile.TemporaryDirectory() as work:
            cwd = Path(work).resolve()
            with mock.patch.object(sandbox, "wsl_available", return_value=False), \
                    mock.patch.object(sandbox.subprocess, "run") as runner:
                with self.assertRaises(RuntimeError):
                    sandbox.run(["true"], cwd, backend="wsl", distro="Ubuntu")
                runner.assert_not_called()
            with mock.patch.object(sandbox, "wsl_available", return_value=True), \
                    mock.patch.object(sandbox.subprocess, "run") as runner:
                runner.return_value = subprocess.CompletedProcess(["x"], 0, "ok", "")
                proc = sandbox.run(["true"], cwd, backend="wsl", distro="Ubuntu")
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(runner.call_args.args[0][:5],
                                 ["wsl.exe", "-d", "Ubuntu", "--cd", str(cwd)])
                self.assertEqual(runner.call_args.kwargs["shell"], False)

    def test_wsl_rejects_junction_cwd(self):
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
                    sandbox.wsl_argv(["true"], link, "Ubuntu")
            finally:
                link.rmdir()

    def test_cli_plan_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as work:
            cwd = Path(work).resolve()
            plan = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(ROOT / "tools" / "sandbox.py"),
                 "plan", "--cwd", str(cwd), "--image", "alpine", "--", "echo", "ok"],
                capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(plan.returncode, 0, plan.stderr)
            self.assertIn("--network", plan.stdout)
            self.assertIn("alpine", plan.stdout)
            bad = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(ROOT / "tools" / "sandbox.py"),
                 "run", "--cwd", str(cwd), "--image", "alpine", "--", "true"],
                capture_output=True, text=True, encoding="utf-8", check=False,
                env={**os.environ, "PATH": ""})
            self.assertEqual(bad.returncode, 2)
            self.assertIn("docker sandbox unavailable", bad.stderr)

    def test_cli_wsl_plan_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as work:
            cwd = Path(work).resolve()
            plan = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(ROOT / "tools" / "sandbox.py"),
                 "plan", "--backend", "wsl", "--distro", "Ubuntu", "--cwd", str(cwd),
                 "--", "echo", "ok"],
                capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(plan.returncode, 0, plan.stderr)
            args = json.loads(plan.stdout)
            self.assertEqual(args[:5], ["wsl.exe", "-d", "Ubuntu", "--cd", str(cwd)])
            self.assertEqual(args[5:], ["--", "echo", "ok"])
            bad = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(ROOT / "tools" / "sandbox.py"),
                 "run", "--backend", "wsl", "--distro", "Ubuntu", "--cwd", str(cwd),
                 "--", "true"],
                capture_output=True, text=True, encoding="utf-8", check=False,
                env={**os.environ, "PATH": ""})
            self.assertEqual(bad.returncode, 2)
            self.assertIn("wsl sandbox unavailable", bad.stderr)

    def test_cli_none_requires_unsafe_flag(self):
        with tempfile.TemporaryDirectory() as work:
            cwd = Path(work).resolve()
            refused = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(ROOT / "tools" / "sandbox.py"),
                 "run", "--backend", "none", "--cwd", str(cwd), "--",
                 sys.executable, "-c", "print('ok')"],
                capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(refused.returncode, 2)
            self.assertIn("backend=none requires unsafe_no_sandbox=True", refused.stderr)
            allowed = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(ROOT / "tools" / "sandbox.py"),
                 "run", "--backend", "none", "--unsafe-no-sandbox", "--cwd", str(cwd),
                 "--", sys.executable, "-c", "print('ok')"],
                capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(allowed.returncode, 0, allowed.stderr)
            self.assertIn("ok", allowed.stdout)
            self.assertIn("WARNING: running without sandbox", allowed.stderr)

    def test_real_docker_run_only_when_available(self):
        if not shutil.which("docker"):
            self.skipTest("docker unavailable")
        if os.environ.get("HACHI_SANDBOX_DOCKER_IT") != "1":
            self.skipTest("real docker run disabled by default; set HACHI_SANDBOX_DOCKER_IT=1")
        with tempfile.TemporaryDirectory() as work:
            cwd = Path(work).resolve()
            proc = sandbox.run(["/bin/echo", "sandbox-ok"], cwd, "alpine", timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("sandbox-ok", proc.stdout)


if __name__ == "__main__":
    unittest.main()
