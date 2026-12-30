"""Contract tests for hooks/verify.ps1 JSON/affected reports and hachi verify flags."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PWSH = shutil.which("pwsh")
GIT = shutil.which("git")

CHECK_IDS = [
    "index",
    "claims-check",
    "skills-link",
    "sync-shared",
    "tests",
    "skills-check",
    "re-pin",
    "eval-catalog",
    "trace-check",
    "approval-scan",
    "approval-scan-skills",
    "style-gate",
    "domains",
    "roots-gate",
    "journal-sync",
    "task-evidence",
]


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def git_env(**extra):
    blocked = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX",
               "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"}
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in blocked}
    env.update(extra)
    return env


class VerifyReportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.log = self.work / "ran.log"

    def build_fixture(self, root, with_git=False):
        for folder in ("scripts", "hooks", "tests", "tools", "skills", "domains"):
            (root / folder).mkdir(parents=True, exist_ok=True)
        for rel in ("AGENTS.md", "README.md", "USAGE.md", "skills/README.md"):
            write(root / rel, "map\n")
        write(root / "index.html", "index\n")
        write(root / "EVAL_CATALOG.md", "catalog\n")
        write(root / "tests" / "__init__.py", "")
        shutil.copyfile(ROOT / "hooks" / "verify.ps1", root / "hooks" / "verify.ps1")
        shutil.copyfile(ROOT / "tools" / "affected.py", root / "tools" / "affected.py")
        shutil.copyfile(ROOT / "tools" / "hachi.ps1", root / "tools" / "hachi.ps1")
        write(root / "scripts" / "index.py",
              "import sys\nfrom pathlib import Path\n"
              "Path(sys.argv[2]).write_text('index\\n', encoding='utf-8')\n")
        write(root / "scripts" / "skills-link.ps1",
              "param([switch]$Check)\n"
              "Write-Output 'SKILLS-LINK-OK'\n"
              "[Console]::Error.WriteLine('SKILLS-LINK-ERR')\n"
              "exit 0\n")
        write(root / "scripts" / "sync-shared.ps1", "exit 0\n")
        write(root / "scripts" / "export-kit.py", "import sys\nsys.exit(0)\n")
        write(root / "scripts" / "re-pin.py", "import sys\nsys.exit(0)\n")
        write(root / "tools" / "eval-catalog.py",
              "import sys\nfrom pathlib import Path\n"
              "Path(sys.argv[1]).write_text('catalog\\n', encoding='utf-8')\n")
        for name in ("claims-check.py", "trace-check.py", "skills-check.py",
                     "approval-scan.py", "manifest-check.py", "style_gate.py"):
            write(root / "tools" / name, "import sys\nsys.exit(0)\n")
        write(root / "tools" / "discipline_gate.py",
              "import sys\nprint('discipline-gate: ok')\nsys.exit(0)\n")
        write(root / "domains" / "check.py", "print('DOMAINS-OK')\n")
        write(root / "tools" / "alpha.py", "VALUE = 1\n")
        write(root / "tools" / "beta.py", "VALUE = 1\n")
        for name in ("alpha", "beta"):
            write(root / "tests" / f"test_{name}.py", (
                "import os\n"
                "import sys\n"
                "from pathlib import Path\n"
                "import unittest\n"
                "sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))\n"
                f"import {name}\n"
                f"class {name.capitalize()}Test(unittest.TestCase):\n"
                "    def test_value(self):\n"
                f"        self.assertEqual({name}.VALUE, 1)\n"
                "        log = os.environ.get('HACHI_TEST_LOG')\n"
                "        if log:\n"
                "            with open(log, 'a', encoding='utf-8') as handle:\n"
                f"                handle.write('{name}\\n')\n"))
        if with_git:
            self.git(root, "init", "-q")
            self.git(root, "config", "user.email", "tester@localhost")
            self.git(root, "config", "user.name", "Test")
            self.git(root, "add", ".")
            self.git(root, "commit", "-q", "-m", "init")
        return root

    def git(self, root, *args):
        return subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=True, env=git_env())

    def run_verify(self, root, *args, env=None):
        command = [PWSH, "-NoProfile", "-File",
                   str(root / "hooks" / "verify.ps1"), *args]
        return subprocess.run(
            command, cwd=root, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120, check=False,
            env=env or dict(os.environ))

    def test_json_full_report_has_schema_and_clean_stdout(self):
        if not PWSH:
            self.skipTest("PowerShell 7 required")
        root = self.build_fixture(self.work / "repo")
        proc = self.run_verify(root, "-Json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["schema"], 1)
        self.assertEqual(report["mode"], "full")
        self.assertIsNone(report["reason"])
        self.assertEqual(report["changed_files"], [])
        self.assertEqual([check["id"] for check in report["checks"]], CHECK_IDS)
        for check in report["checks"]:
            self.assertEqual(set(check), {"id", "status", "exit_code",
                                           "elapsed_ms", "detail"})
            self.assertEqual(check["status"], "ok", check)
            self.assertEqual(check["exit_code"], 0, check)
            self.assertIsInstance(check["elapsed_ms"], int)
            self.assertGreaterEqual(check["elapsed_ms"], 0)
            self.assertTrue(check["detail"])
        tests_check = next(c for c in report["checks"] if c["id"] == "tests")
        self.assertRegex(tests_check["detail"], r"^Ran 2 tests in ")
        self.assertEqual(report["summary"],
                         {"ok": len(CHECK_IDS), "failed": 0, "skipped": 0})
        self.assertNotIn("SKILLS-LINK-OK", proc.stdout)
        self.assertNotIn("SKILLS-LINK-ERR", proc.stdout)
        self.assertNotIn("DOMAINS-OK", proc.stdout)
        (root / "scripts" / "export-kit.py").unlink()
        kit = self.run_verify(root, "-Json")
        self.assertEqual(kit.returncode, 0, kit.stdout + kit.stderr)
        kit_report = json.loads(kit.stdout)
        self.assertEqual(
            [check["id"] for check in kit_report["checks"]],
            [name if name != "re-pin" else "manifest-check" for name in CHECK_IDS])

    def test_text_output_unchanged_on_fixture(self):
        if not PWSH:
            self.skipTest("PowerShell 7 required")
        root = self.build_fixture(self.work / "repo")
        proc = self.run_verify(root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        lines = proc.stdout.splitlines()
        self.assertEqual(len(lines), 4, proc.stdout)
        self.assertEqual(lines[0], "SKILLS-LINK-OK")
        self.assertRegex(lines[1], r"^Ran 2 tests in ")
        self.assertEqual(lines[2], "DOMAINS-OK")
        self.assertEqual(lines[3], "verify: OK")
        self.assertNotIn("FAIL:", proc.stdout)

    def test_text_and_json_failure_keep_messages_and_exit_code(self):
        if not PWSH:
            self.skipTest("PowerShell 7 required")
        root = self.build_fixture(self.work / "repo")
        (root / "scripts" / "sync-shared.ps1").unlink()
        write(root / "tests" / "test_broken.py", (
            "import unittest\n"
            "class BrokenTest(unittest.TestCase):\n"
            "    def test_boom(self):\n"
            "        self.fail('boom')\n"))
        text = self.run_verify(root)
        self.assertEqual(text.returncode, 1, text.stdout + text.stderr)
        self.assertIn("FAIL: нет обязательного scripts\\sync-shared.ps1", text.stdout)
        self.assertIn("FAIL: test_boom", text.stdout)
        self.assertIn("FAIL: тесты tests\\ упали "
                      "(python -m unittest discover -s tests)", text.stdout)
        self.assertIn("verify: FAIL (2)", text.stdout)
        proc = self.run_verify(root, "-Json")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        by_id = {check["id"]: check for check in report["checks"]}
        self.assertEqual(by_id["sync-shared"]["status"], "fail")
        self.assertEqual(by_id["tests"]["status"], "fail")
        self.assertEqual(report["summary"],
                         {"ok": len(CHECK_IDS) - 2, "failed": 2, "skipped": 0})

    def test_affected_on_git_repo_selects_only_needed_test(self):
        if not PWSH or not GIT:
            self.skipTest("PowerShell 7 and git required")
        root = self.build_fixture(self.work / "repo", with_git=True)
        write(root / "tools" / "alpha.py", "VALUE = 1\n# changed\n")
        env = git_env(HACHI_TEST_LOG=str(self.log))
        proc = self.run_verify(root, "-Affected", "-Json", env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["mode"], "affected")
        self.assertIsNone(report["reason"])
        self.assertEqual(report["changed_files"], ["tools/alpha.py"])
        tests_check = next(c for c in report["checks"] if c["id"] == "tests")
        self.assertEqual(tests_check["status"], "ok")
        self.assertRegex(tests_check["detail"], r"^Ran 1 test in ")
        self.assertIn("tests.test_alpha", tests_check["detail"])
        self.assertNotIn("tests.test_beta", tests_check["detail"])
        self.assertEqual(self.log.read_text(encoding="utf-8").splitlines(), ["alpha"])
        self.assertEqual(report["summary"],
                         {"ok": len(CHECK_IDS), "failed": 0, "skipped": 0})

    def test_affected_without_changes_falls_back_to_full_with_reason(self):
        if not PWSH or not GIT:
            self.skipTest("PowerShell 7 and git required")
        root = self.build_fixture(self.work / "repo", with_git=True)
        env = git_env(HACHI_TEST_LOG=str(self.log))
        proc = self.run_verify(root, "-Affected", "-Json", env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["mode"], "full")
        self.assertEqual(report["reason"], "no changes")
        self.assertEqual(report["changed_files"], [])
        tests_check = next(c for c in report["checks"] if c["id"] == "tests")
        self.assertRegex(tests_check["detail"], r"^Ran 2 tests in ")
        self.assertEqual(sorted(self.log.read_text(encoding="utf-8").splitlines()),
                         ["alpha", "beta"])

    def test_affected_without_git_falls_back_to_full_with_reason(self):
        if not PWSH:
            self.skipTest("PowerShell 7 required")
        root = self.build_fixture(self.work / "repo")
        env = git_env(GIT_CEILING_DIRECTORIES=str(root.parent),
                       HACHI_TEST_LOG=str(self.log))
        proc = self.run_verify(root, "-Affected", "-Json", env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["mode"], "full")
        self.assertTrue(report["reason"].startswith("git unavailable:"), report["reason"])
        self.assertEqual(report["changed_files"], [])
        tests_check = next(c for c in report["checks"] if c["id"] == "tests")
        self.assertRegex(tests_check["detail"], r"^Ran 2 tests in ")
        self.assertEqual(sorted(self.log.read_text(encoding="utf-8").splitlines()),
                         ["alpha", "beta"])

    def test_affected_without_matching_tests_marks_tests_skipped(self):
        if not PWSH or not GIT:
            self.skipTest("PowerShell 7 and git required")
        root = self.build_fixture(self.work / "repo", with_git=True)
        write(root / "README.md", "changed docs\n")
        proc = self.run_verify(root, "-Affected", "-Json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["mode"], "affected")
        self.assertEqual(report["changed_files"], ["README.md"])
        tests_check = next(c for c in report["checks"] if c["id"] == "tests")
        self.assertEqual(tests_check["status"], "skip")
        self.assertEqual(tests_check["detail"], "no affected tests")
        self.assertEqual(tests_check["exit_code"], 0)
        self.assertEqual(report["summary"],
                         {"ok": len(CHECK_IDS) - 1, "failed": 0, "skipped": 1})

    def test_hachi_verify_affected_json_end_to_end(self):
        if not PWSH or not GIT:
            self.skipTest("PowerShell 7 and git required")
        root = self.build_fixture(self.work / "repo", with_git=True)
        write(root / "tools" / "alpha.py", "VALUE = 1\n# changed\n")
        env = git_env(HACHI_TEST_LOG=str(self.log))
        proc = subprocess.run(
            [PWSH, "-NoProfile", "-File",
             str(root / "tools" / "hachi.ps1"), "verify", "--affected", "--json"],
            cwd=root, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120, check=False, env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["schema"], 1)
        self.assertEqual(report["mode"], "affected")
        self.assertEqual(report["changed_files"], ["tools/alpha.py"])
        tests_check = next(c for c in report["checks"] if c["id"] == "tests")
        self.assertRegex(tests_check["detail"], r"^Ran 1 test in ")
        self.assertIn("tests.test_alpha", tests_check["detail"])
        self.assertNotIn("tests.test_beta", tests_check["detail"])
        self.assertEqual(self.log.read_text(encoding="utf-8").splitlines(), ["alpha"])

    def test_hachi_forwards_json_and_affected_flags(self):
        if not PWSH:
            self.skipTest("PowerShell 7 required")
        kit = self.work / "kit"
        for folder in ("tools", "scripts", "hooks"):
            (kit / folder).mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / "tools" / "hachi.ps1", kit / "tools" / "hachi.ps1")
        write(kit / "tools" / "skills-check.py",
              "print('PRECHECK-NOISE')\n")
        write(kit / "tools" / "approval-scan.py",
              "print('APPROVAL-NOISE')\n")
        write(kit / "scripts" / "skills-link.ps1",
              "Write-Output 'LINK-NOISE'\nexit 0\n")
        write(kit / "scripts" / "index.py",
              "print('INDEX-NOISE')\n")
        write(kit / "hooks" / "verify.ps1", (
            "param([switch]$Json, [switch]$Affected)\n"
            "$parts = @()\n"
            "if ($Json) { $parts += 'JSON' }\n"
            "if ($Affected) { $parts += 'AFFECTED' }\n"
            "Write-Output ('FAKE-VERIFY:' + ($parts -join ','))\n"
            "exit 0\n"))
        hachi = str(kit / "tools" / "hachi.ps1")

        def run(*args):
            return subprocess.run(
                [PWSH, "-NoProfile", "-File", hachi, "verify", *args],
                cwd=kit, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=60, check=False)

        both = run("--json", "--affected")
        self.assertEqual(both.returncode, 0, both.stdout + both.stderr)
        self.assertEqual(both.stdout.strip(), "FAKE-VERIFY:JSON,AFFECTED")
        reverse = run("--affected", "--json")
        self.assertEqual(reverse.returncode, 0, reverse.stdout + reverse.stderr)
        self.assertEqual(reverse.stdout.strip(), "FAKE-VERIFY:JSON,AFFECTED")
        only_json = run("--json")
        self.assertEqual(only_json.returncode, 0, only_json.stdout + only_json.stderr)
        self.assertEqual(only_json.stdout.strip(), "FAKE-VERIFY:JSON")
        for output in (both.stdout, reverse.stdout, only_json.stdout):
            self.assertNotIn("PRECHECK-NOISE", output)
            self.assertNotIn("APPROVAL-NOISE", output)
            self.assertNotIn("LINK-NOISE", output)
            self.assertNotIn("INDEX-NOISE", output)
        write(kit / "tools" / "skills-check.py",
              "import sys\nprint('PRECHECK-FAIL')\nsys.exit(2)\n")
        failed = run("--json", "--affected")
        self.assertEqual(failed.returncode, 2, failed.stdout + failed.stderr)
        failure_report = json.loads(failed.stdout)
        self.assertEqual(failure_report["schema"], 1)
        self.assertEqual(failure_report["mode"], "affected")
        self.assertEqual(failure_report["checks"][0]["id"], "precheck")
        self.assertEqual(failure_report["checks"][0]["status"], "fail")
        self.assertEqual(failure_report["summary"]["failed"], 1)
        self.assertNotIn("PRECHECK-FAIL", failed.stdout)
        bogus = run("--json", "--bogus")
        self.assertEqual(bogus.returncode, 2, bogus.stdout + bogus.stderr)
        bogus_report = json.loads(bogus.stdout)
        self.assertEqual(bogus_report["checks"][0]["id"], "arguments")
        self.assertEqual(bogus_report["summary"]["failed"], 1)


if __name__ == "__main__":
    unittest.main()
