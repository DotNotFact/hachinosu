"""Tests for tools/tier_runner.py and tiers.toml."""
import ctypes
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import tier_runner

GIT = shutil.which("git")


def _git_env():
    blocked = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX",
               "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"}
    return {k: v for k, v in os.environ.items() if k.upper() not in blocked}


def toml_str(value):
    return json.dumps(value, ensure_ascii=False)


def cmd_list(cmd):
    return "[" + ", ".join(toml_str(part) for part in cmd) + "]"


def render_config(tiers):
    lines = ["schema = 1", ""]
    for tier in tiers:
        lines.append(f"[tier.{tier['number']}]")
        lines.append(f"budget_s = {tier['budget_s']}")
        on = tier.get("on", ["agent_step"])
        lines.append("on = [" + ", ".join(toml_str(item) for item in on) + "]")
        if "includes" in tier:
            lines.append("includes = [" + ", ".join(str(item) for item in tier["includes"]) + "]")
        lines.append("checks = [")
        for check_id, cmd in tier["checks"]:
            lines.append(f"  {{ id = {toml_str(check_id)}, cmd = {cmd_list(cmd)} }},")
        lines.append("]")
        lines.append("")
    return "\n".join(lines)


def run_runner(args, timeout=60, env=None):
    return subprocess.run(
        [sys.executable, "-B", "-X", "utf8",
         str(ROOT / "tools" / "tier_runner.py"), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, check=False, env=env)


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def process_alive(pid):
    if os.name == "nt":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


class TierRunnerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def write_config(self, tiers, name="tiers.toml"):
        path = self.root / name
        path.write_text(render_config(tiers), encoding="utf-8")
        return path

    def test_valid_config_runs_includes_in_order_and_json(self):
        config = self.write_config([
            {"number": 0, "budget_s": 30,
             "checks": [("zero", [sys.executable, "-c", "print('tier-zero')"])]},
            {"number": 1, "budget_s": 30, "includes": [0],
             "checks": [("one", [sys.executable, "-c", "print('tier-one')"])]},
            {"number": 2, "budget_s": 30, "includes": [1],
             "checks": [("two", [sys.executable, "-c", "print('tier-two')"])]},
        ])
        proc = run_runner(["--root", str(self.root), "--config", str(config),
                            "--tier", "1", "--base", "HEAD", "--json"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["schema"], 1)
        self.assertEqual(report["tier"], 1)
        self.assertEqual(report["tiers"], [0, 1])
        self.assertEqual(report["mode"], "full")
        self.assertEqual([check["id"] for check in report["checks"]], ["zero", "one"])
        self.assertEqual([check["status"] for check in report["checks"]], ["ok", "ok"])
        self.assertIn("tier-zero", report["checks"][0]["stdout"])
        self.assertIn("tier-one", report["checks"][1]["stdout"])
        self.assertNotIn("tier-two", proc.stdout)
        self.assertEqual(report["summary"]["ok"], 2)
        self.assertEqual(report["summary"]["failed"], 0)
        self.assertFalse(report["slo_violation"])
        self.assertTrue(report["ok"])
        self.assertEqual(report["exit_code"], 0)
        full = run_runner(["--root", str(self.root), "--config", str(config),
                            "--tier", "2", "--base", "HEAD", "--json"])
        self.assertEqual(full.returncode, 0, full.stdout + full.stderr)
        full_report = json.loads(full.stdout)
        self.assertEqual(full_report["tiers"], [0, 1, 2])
        self.assertEqual([check["id"] for check in full_report["checks"]],
                         ["zero", "one", "two"])
        text = run_runner(["--root", str(self.root), "--config", str(config),
                            "--tier", "0", "--base", "HEAD"])
        self.assertEqual(text.returncode, 0, text.stdout + text.stderr)
        self.assertIn("tier 0: PASS", text.stdout)

    def test_base_placeholder_resolution(self):
        config = self.write_config([
            {"number": 0, "budget_s": 30,
             "checks": [("echo-base", [sys.executable, "-c",
                                         "import sys; print(sys.argv[1])", "{base}"])]},
        ])
        default = run_runner(["--root", str(self.root), "--config", str(config),
                               "--tier", "0", "--json"])
        self.assertEqual(default.returncode, 0, default.stdout + default.stderr)
        default_report = json.loads(default.stdout)
        self.assertEqual(default_report["base"], "HEAD")
        self.assertIn("HEAD", default_report["checks"][0]["stdout"])
        custom = run_runner(["--root", str(self.root), "--config", str(config),
                              "--tier", "0", "--base", "abc1234", "--json"])
        self.assertEqual(custom.returncode, 0, custom.stdout + custom.stderr)
        custom_report = json.loads(custom.stdout)
        self.assertEqual(custom_report["base"], "abc1234")
        self.assertIn("abc1234", custom_report["checks"][0]["stdout"])

    def test_invalid_toml_and_schema_exit_2(self):
        valid_tier0 = ("schema = 1\n[tier.0]\nbudget_s = 5\n"
                        "checks = [{ id = 'x', cmd = ['python', '-c', 'print(1)'] }]\n")
        cases = {
            "broken-toml": "schema = = 1\n",
            "wrong-schema": valid_tier0.replace("schema = 1", "schema = 2"),
            "missing-tiers": "schema = 1\n",
            "zero-budget": valid_tier0.replace("budget_s = 5", "budget_s = 0"),
            "string-budget": valid_tier0.replace("budget_s = 5", 'budget_s = "5"'),
            "empty-cmd": valid_tier0.replace(
                "cmd = ['python', '-c', 'print(1)']", "cmd = []"),
            "non-string-cmd": valid_tier0.replace(
                "cmd = ['python', '-c', 'print(1)']", "cmd = ['python', 1]"),
            "missing-cmd": valid_tier0.replace(
                ", cmd = ['python', '-c', 'print(1)']", ""),
            "cycle": (
                "schema = 1\n"
                "[tier.0]\nbudget_s = 5\nincludes = [1]\n"
                "checks = [{ id = 'a', cmd = ['python', '-c', 'print(1)'] }]\n"
                "[tier.1]\nbudget_s = 5\nincludes = [0]\n"
                "checks = [{ id = 'b', cmd = ['python', '-c', 'print(2)'] }]\n"),
            "unknown-include": (
                "schema = 1\n"
                "[tier.0]\nbudget_s = 5\nincludes = [4]\n"
                "checks = [{ id = 'a', cmd = ['python', '-c', 'print(1)'] }]\n"),
            "bad-tier-key": (
                "schema = 1\n"
                "[tier.x]\nbudget_s = 5\n"
                "checks = [{ id = 'a', cmd = ['python', '-c', 'print(1)'] }]\n"),
        }
        for name, text in cases.items():
            with self.subTest(case=name):
                path = self.root / f"{name}.toml"
                path.write_text(text, encoding="utf-8")
                proc = run_runner(["--root", str(self.root), "--config", str(path),
                                    "--tier", "0", "--json"])
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                error = json.loads(proc.stdout)
                self.assertEqual(error["exit_code"], 2)
                self.assertIn("error", error)
        missing = run_runner(["--root", str(self.root),
                               "--config", str(self.root / "absent.toml"),
                               "--tier", "0", "--json"])
        self.assertEqual(missing.returncode, 2, missing.stdout + missing.stderr)
        unknown_tier = run_runner(["--root", str(self.root),
                                    "--config", str(self.write_config([
                                        {"number": 0, "budget_s": 5,
                                         "checks": [("x", [sys.executable, "-c", "print(1)"])]}])),
                                    "--tier", "7", "--json"])
        self.assertEqual(unknown_tier.returncode, 2, unknown_tier.stdout + unknown_tier.stderr)
        no_tier = run_runner(["--root", str(self.root), "--json"])
        self.assertEqual(no_tier.returncode, 2, no_tier.stdout + no_tier.stderr)

    def test_failed_command_exit_1(self):
        config = self.write_config([
            {"number": 0, "budget_s": 30,
             "checks": [("bad", [sys.executable, "-c",
                                  "import sys; print('bad-output'); sys.exit(3)"])]},
        ])
        proc = run_runner(["--root", str(self.root), "--config", str(config),
                            "--tier", "0", "--json"])
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        check = report["checks"][0]
        self.assertEqual(check["status"], "fail")
        self.assertEqual(check["exit_code"], 3)
        self.assertIn("bad-output", check["stdout"])
        self.assertFalse(report["ok"])
        self.assertEqual(report["summary"]["failed"], 1)

    def test_blocked_command_exit_3(self):
        config = self.write_config([
            {"number": 0, "budget_s": 30,
             "checks": [("missing", ["definitely-not-a-real-command-hachinosu"])]},
        ])
        proc = run_runner(["--root", str(self.root), "--config", str(config),
                            "--tier", "0", "--json"])
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["checks"][0]["status"], "blocked")
        self.assertEqual(report["exit_code"], 3)
        self.assertEqual(report["summary"]["blocked"], 1)

    def test_policy_shell_wrapper_exit_4(self):
        config = self.write_config([
            {"number": 0, "budget_s": 30,
             "checks": [("shell", ["sh", "-c", "echo hi"])]},
        ])
        proc = run_runner(["--root", str(self.root), "--config", str(config),
                            "--tier", "0", "--json"])
        self.assertEqual(proc.returncode, 4, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["exit_code"], 4)
        self.assertIn("policy", report["error"])

    def test_timeout_kills_process_tree_and_flags_slo(self):
        parent = self.root / "spawn_tree.py"
        child_pid_file = self.root / "child.pid"
        parent_pid_file = self.root / "parent.pid"
        write(parent, (
            "import os\n"
            "import subprocess\n"
            "import sys\n"
            "import time\n"
            "from pathlib import Path\n"
            "child_code = (\n"
            "    'import os, sys, time\\n'\n"
            "    'from pathlib import Path\\n'\n"
            "    'Path(sys.argv[1]).write_text(str(os.getpid()))\\n'\n"
            "    'time.sleep(60)\\n'\n"
            ")\n"
            "Path(sys.argv[2]).write_text(str(os.getpid()))\n"
            "subprocess.Popen([sys.executable, '-c', child_code, sys.argv[1]])\n"
            "deadline = time.time() + 20\n"
            "while not Path(sys.argv[1]).exists() and time.time() < deadline:\n"
            "    time.sleep(0.05)\n"
            "time.sleep(60)\n"))
        config = self.write_config([
            {"number": 0, "budget_s": 3,
             "checks": [("tree", [sys.executable, str(parent),
                                   str(child_pid_file), str(parent_pid_file)])]},
        ])
        started = time.monotonic()
        proc = run_runner(["--root", str(self.root), "--config", str(config),
                            "--tier", "0", "--json"], timeout=30)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 25)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertTrue(report["slo_violation"])
        self.assertTrue(report["checks"][0]["timed_out"])
        self.assertTrue(report["checks"][0]["slo_violation"])
        self.assertEqual(report["checks"][0]["status"], "fail")
        self.assertEqual(report["exit_code"], 1)
        self.assertEqual(report["summary"]["timed_out"], 1)
        self.assertTrue(child_pid_file.exists(), "child did not start before timeout")
        self.assertTrue(parent_pid_file.exists(), "parent did not start before timeout")
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        parent_pid = int(parent_pid_file.read_text(encoding="utf-8").strip())
        for _ in range(50):
            if not process_alive(child_pid) and not process_alive(parent_pid):
                break
            time.sleep(0.1)
        self.assertFalse(process_alive(child_pid), f"child {child_pid} survived timeout")
        self.assertFalse(process_alive(parent_pid), f"parent {parent_pid} survived timeout")

    def test_repository_tiers_config_is_valid(self):
        config = tier_runner.load_config(ROOT / "tiers.toml")
        self.assertEqual(sorted(config["tiers"]), [0, 1, 2])
        self.assertEqual(config["tiers"][1]["includes"], [0])
        self.assertEqual(config["tiers"][2]["includes"], [1])
        for number, tier in config["tiers"].items():
            self.assertGreater(tier["budget_s"], 0)
            self.assertTrue(tier["checks"], f"tier {number} has no checks")
        unit = [check for check in config["tiers"][0]["checks"] if check["id"] == "unit"]
        self.assertEqual(len(unit), 1)
        self.assertIn("tools/affected.py", unit[0]["cmd"])
        self.assertIn("{base}", unit[0]["cmd"])


class TierRunnerAffectedTests(unittest.TestCase):
    def setUp(self):
        if not GIT:
            self.skipTest("git required")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=True, env=_git_env())

    def init_repo(self):
        self.git("init", "-q")
        self.git("config", "user.email", "tester@localhost")
        self.git("config", "user.name", "Test")
        write(self.root / "tools" / "a.py", "VALUE = 1\n")
        write(self.root / "tools" / "b.py", "VALUE = 1\n")
        write(self.root / "tests" / "test_a.py", (
            "import sys\n"
            "from pathlib import Path\n"
            "import unittest\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))\n"
            "import a\n"
            "class T(unittest.TestCase):\n"
            "    def test_a(self):\n"
            "        self.assertEqual(a.VALUE, 1)\n"))
        write(self.root / "tests" / "test_b.py", (
            "import sys\n"
            "from pathlib import Path\n"
            "import unittest\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))\n"
            "import b\n"
            "class T(unittest.TestCase):\n"
            "    def test_b(self):\n"
            "        self.assertEqual(b.VALUE, 1)\n"))
        config = self.root / "tiers.toml"
        config.write_text(render_config([
            {"number": 0, "budget_s": 60,
             "checks": [("unit", [sys.executable, "-m", "unittest", "{affected}"])]},
        ]), encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "init")
        return config

    def test_affected_selection_on_temp_git_repo(self):
        config = self.init_repo()
        write(self.root / "tools" / "a.py", "VALUE = 1\n# changed\n")
        proc = run_runner(["--root", str(self.root), "--config", str(config),
                            "--tier", "0", "--base", "HEAD", "--affected", "--json"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["mode"], "affected")
        self.assertIsNone(report["reason"])
        self.assertEqual(report["changed_files"], ["tools/a.py"])
        self.assertEqual(report["selected_tests"], ["tests/test_a.py"])
        check = report["checks"][0]
        self.assertIn("tests.test_a", check["cmd"])
        self.assertNotIn("tests.test_b", check["cmd"])
        self.assertIn("Ran 1 test", check["stderr"])
        self.assertEqual(check["status"], "ok")

    def test_empty_affected_skips_check(self):
        config = self.init_repo()
        write(self.root / "README.md", "# docs only\n")
        proc = run_runner(["--root", str(self.root), "--config", str(config),
                            "--tier", "0", "--base", "HEAD", "--affected", "--json"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["mode"], "affected")
        self.assertEqual(report["changed_files"], ["README.md"])
        self.assertEqual(report["selected_tests"], [])
        self.assertEqual(report["checks"][0]["status"], "skip")
        self.assertEqual(report["summary"]["skipped"], 1)
        self.assertTrue(report["ok"])

    def test_affected_without_git_falls_back_to_full(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            write(root / "tests" / "test_a.py", (
                "import unittest\nclass T(unittest.TestCase):\n"
                "    def test_a(self):\n        self.assertTrue(1)\n"))
            write(root / "tests" / "test_b.py", (
                "import unittest\nclass T(unittest.TestCase):\n"
                "    def test_b(self):\n        self.assertTrue(1)\n"))
            config = root / "tiers.toml"
            config.write_text(render_config([
                {"number": 0, "budget_s": 60,
                 "checks": [("unit", [sys.executable, "-m", "unittest", "{affected}"])]},
            ]), encoding="utf-8")
            proc = run_runner(["--root", str(root), "--config", str(config),
                                "--tier", "0", "--base", "HEAD", "--affected", "--json"],
                               env=dict(os.environ, GIT_CEILING_DIRECTORIES=str(root.parent)))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["mode"], "full")
            self.assertTrue(report["reason"].startswith("git unavailable:"))
            self.assertIn("tests.test_a", report["checks"][0]["cmd"])
            self.assertIn("tests.test_b", report["checks"][0]["cmd"])
            self.assertIn("Ran 2 tests", report["checks"][0]["stderr"])

    def test_unresolved_dependency_falls_back_to_full(self):
        config = self.init_repo()
        write(self.root / "tests" / "test_dyn.py", (
            "import importlib\n"
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_dyn(self):\n"
            "        try:\n"
            "            importlib.import_module(str(object()))\n"
            "        except Exception as exc:\n"
            "            self.assertTrue(exc)\n"))
        write(self.root / "tools" / "a.py", "VALUE = 1\n# changed\n")
        proc = run_runner(["--root", str(self.root), "--config", str(config),
                            "--tier", "0", "--base", "HEAD", "--affected", "--json"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["mode"], "full")
        self.assertTrue(report["reason"].startswith("unresolved dependency:"))
        self.assertIn("tests.test_a", report["checks"][0]["cmd"])
        self.assertIn("tests.test_dyn", report["checks"][0]["cmd"])
        self.assertIn("Ran 3 tests", report["checks"][0]["stderr"])


if __name__ == "__main__":
    unittest.main()
