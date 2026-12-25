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
                env={**__import__("os").environ, "PATH": ""})
            self.assertEqual(bad.returncode, 2)
            self.assertIn("docker sandbox unavailable", bad.stderr)


if __name__ == "__main__":
    unittest.main()
