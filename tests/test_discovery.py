import contextlib
import io
import json
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "discovery.py"
sys.path.insert(0, str(ROOT / "tools"))
import discovery

UNITTEST_LOG = """test_fail (tests.test_sample.SampleTests) ... FAIL
test_error (tests.test_sample.SampleTests) ... ERROR
======================================================================
FAIL: test_fail (tests.test_sample.SampleTests)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "tests/test_sample.py", line 5, in test_fail
AssertionError: 1 != 2

======================================================================
ERROR: test_error (tests.test_sample.SampleTests)
----------------------------------------------------------------------
RuntimeError: boom
"""

PYTEST_LOG = """============================= test session starts =============================
tests/test_sample.py .F
=================================== FAILURES ===================================
___________________________________ test_fail ___________________________________
    def test_fail():
>       assert 1 == 2
E       assert 1 == 2
tests/test_sample.py:5: AssertionError
=========================== short test summary info ============================
FAILED tests/test_sample.py::test_fail - AssertionError: assert 1 == 2
ERROR tests/test_sample.py::test_error - RuntimeError: boom
1 failed, 1 passed, 1 error in 0.12s
"""

JUNIT_XML = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites>
  <testsuite name="suite" tests="4" failures="1" errors="1">
    <testcase classname="tests.test_x" name="test_ok" time="0.01"/>
    <testcase classname="tests.test_x" name="test_fail" time="0.02">
      <failure message="assert 1 == 2" type="AssertionError">trace</failure>
    </testcase>
    <testcase classname="tests.test_x" name="test_error" time="0.03">
      <error message="boom" type="RuntimeError">trace</error>
    </testcase>
    <testcase classname="tests.test_x" name="test_skip">
      <skipped message="skip"/>
    </testcase>
  </testsuite>
</testsuites>
"""

CI_LOG = """[2026-01-01T00:00:00Z] starting pipeline
[step] lint
FAIL: lint check failed
FAILED deploy step
ERROR: timeout while waiting for server
Process completed with exit code 1
exit code 0
[2026-01-01T00:00:05Z] done
"""

ISSUES_JSON = json.dumps([
    {"number": 12, "title": "Fix flaky test",
     "url": "https://example.com/issues/12", "state": "OPEN"},
    {"number": 13, "title": "Broken docs",
     "url": "https://example.com/issues/13", "state": "CLOSED"},
])


def completed(stdout="", stderr="", returncode=0):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.output = self.root / "state" / "tasks" / "perpetual" / "discovered.jsonl"

    def write_input(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(TOOL), *args],
            capture_output=True, text=True, encoding="utf-8", check=False)

    def read_rows(self, path=None):
        target = path or self.output
        if not target.exists():
            return []
        return [json.loads(line) for line in
                target.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_unittest_log_collects_fail_and_error(self):
        self.write_input("logs/unittest.log", UNITTEST_LOG)
        proc = self.run_cli("collect", "--root", str(self.root),
                             "--input", "logs/unittest.log", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        summary = json.loads(proc.stdout)
        self.assertEqual(summary["events"], 2)
        self.assertEqual(summary["new"], 2)
        self.assertEqual(summary["by_kind"], {"unittest": 2})
        self.assertEqual(summary["output"], str(self.output))
        rows = self.read_rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["kind"] for row in rows}, {"unittest"})
        self.assertEqual({row["status"] for row in rows}, {"needs_review"})
        self.assertEqual({row["source"] for row in rows}, {"logs/unittest.log"})
        self.assertEqual({tuple(row) for row in rows}, {discovery.EVENT_KEYS})
        titles = " ".join(row["title"] for row in rows)
        self.assertIn("test_fail", titles)
        self.assertIn("test_error", titles)

    def test_pytest_log_collects_failed_and_error(self):
        path = self.write_input("logs/pytest.log", PYTEST_LOG)
        events = discovery.parse_pytest(path.read_text(encoding="utf-8"), "logs/pytest.log")
        self.assertEqual(len(events), 2)
        self.assertEqual({event["kind"] for event in events}, {"pytest"})
        titles = " ".join(event["title"] for event in events)
        self.assertIn("tests/test_sample.py::test_fail", titles)
        self.assertIn("tests/test_sample.py::test_error", titles)
        result = discovery.collect(self.root, inputs=[str(path)],
                                    output="custom/pytest.jsonl")
        self.assertEqual(result["new"], 2)
        self.assertTrue((self.root / "custom" / "pytest.jsonl").is_file())

    def test_junit_xml_collects_failure_and_error_only(self):
        self.write_input("reports/junit.xml", JUNIT_XML)
        result = discovery.collect(self.root, inputs=["reports/junit.xml"])
        self.assertEqual(result["events"], 2)
        self.assertEqual(result["by_kind"], {"junit": 2})
        rows = self.read_rows()
        self.assertEqual({row["kind"] for row in rows}, {"junit"})
        titles = {row["title"] for row in rows}
        self.assertEqual(titles, {
            "JUnit failure: tests.test_x.test_fail",
            "JUnit error: tests.test_x.test_error",
        })
        details = " ".join(row["detail"] for row in rows)
        self.assertIn("assert 1 == 2", details)
        self.assertIn("boom", details)
        self.assertNotIn("test_ok", details)
        self.assertNotIn("test_skip", details)

    def test_ci_log_collects_fail_failed_error_and_nonzero_exit(self):
        path = self.write_input("logs/ci.log", CI_LOG)
        events = discovery.parse_ci_log(path.read_text(encoding="utf-8"), "logs/ci.log")
        self.assertEqual(len(events), 4)
        self.assertEqual({event["kind"] for event in events}, {"ci"})
        details = " ".join(event["detail"] for event in events)
        self.assertIn("FAIL: lint check failed", details)
        self.assertIn("FAILED deploy step", details)
        self.assertIn("ERROR: timeout while waiting for server", details)
        self.assertIn("exit code 1", details)
        self.assertNotIn("exit code 0", details)
        self.assertTrue(any("exit code 1" in event["title"] for event in events))

    def test_issues_json_file(self):
        self.write_input("issues.json", ISSUES_JSON)
        proc = self.run_cli("collect", "--root", str(self.root),
                             "--issues-file", "issues.json", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        summary = json.loads(proc.stdout)
        self.assertEqual(summary["events"], 2)
        self.assertEqual(summary["by_kind"], {"issue": 2})
        rows = self.read_rows()
        self.assertTrue(all(row["status"] == "needs_review" for row in rows))
        titles = {row["title"] for row in rows}
        self.assertIn("issue #12: Fix flaky test", titles)
        self.assertIn("issue #13: Broken docs", titles)
        details = " ".join(row["detail"] for row in rows)
        self.assertIn("state=OPEN", details)
        self.assertIn("https://example.com/issues/12", details)

    def test_gh_repo_uses_subprocess_shell_false(self):
        payload = json.dumps([
            {"number": 7, "title": "CI failure",
             "url": "https://example.com/issues/7", "state": "OPEN"},
        ])
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return completed(stdout=payload)

        out = io.StringIO()
        with mock.patch.object(discovery.subprocess, "run", side_effect=fake_run):
            with contextlib.redirect_stdout(out):
                code = discovery.main(
                    ["collect", "--root", str(self.root),
                     "--gh-repo", "owner/repo", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 1)
        argv, kwargs = calls[0]
        self.assertEqual(argv[:4], ["gh", "issue", "list", "--repo"])
        self.assertIn("owner/repo", argv)
        self.assertIn("number,title,url,state", argv)
        self.assertEqual(kwargs["shell"], False)
        summary = json.loads(out.getvalue())
        self.assertEqual(summary["new"], 1)
        rows = self.read_rows()
        self.assertEqual(rows[0]["source"], "gh:owner/repo")
        self.assertEqual(rows[0]["kind"], "issue")
        self.assertIn("issue #7", rows[0]["title"])

    def test_gh_errors_and_invalid_repo_fail_closed(self):
        with mock.patch.object(discovery.subprocess, "run",
                                return_value=completed(stderr="gh: auth failed",
                                                        returncode=1)):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = discovery.main(
                    ["collect", "--root", str(self.root),
                     "--gh-repo", "owner/repo", "--json"])
        self.assertEqual(code, 2)
        self.assertIn("auth failed", err.getvalue())
        self.assertFalse(self.output.exists())
        with mock.patch.object(discovery.subprocess, "run") as runner:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = discovery.main(
                    ["collect", "--root", str(self.root),
                     "--gh-repo", "bad repo", "--json"])
            runner.assert_not_called()
        self.assertEqual(code, 2)
        self.assertIn("invalid repo", err.getvalue())

    def test_dedup_idempotent_and_preserves_status(self):
        log = self.write_input("unittest.log", UNITTEST_LOG)
        first = discovery.collect(self.root, inputs=[log])
        self.assertEqual(first["events"], 2)
        self.assertEqual(first["new"], 2)
        first_bytes = self.output.read_bytes()
        rows = self.read_rows()
        self.assertEqual(len({row["id"] for row in rows}), 2)
        self.assertTrue(all(len(row["id"]) == 64 for row in rows))
        lines = UNITTEST_LOG.splitlines()
        fail_line = next(i for i, line in enumerate(lines, 1)
                          if line.startswith("FAIL: test_fail"))
        expected_id = discovery.event_id(
            "unittest.log", fail_line, lines[fail_line - 1].strip())
        self.assertIn(expected_id, {row["id"] for row in rows})
        second = discovery.collect(self.root, inputs=[log])
        self.assertEqual(second["new"], 0)
        self.assertEqual(second["events"], 2)
        self.assertEqual(self.output.read_bytes(), first_bytes)
        rows[0]["status"] = "done"
        self.output.write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
            encoding="utf-8")
        with log.open("a", encoding="utf-8") as handle:
            handle.write("\nFAIL: test_fail (tests.test_sample.SampleTests)\n")
        third = discovery.collect(self.root, inputs=[log])
        self.assertEqual(third["new"], 1)
        self.assertEqual(third["events"], 3)
        updated = self.read_rows()
        self.assertEqual(len({row["id"] for row in updated}), 3)
        preserved = next(row for row in updated if row["id"] == rows[0]["id"])
        self.assertEqual(preserved["status"], "done")
        self.assertEqual(list(self.output.parent.glob("*.tmp")), [])

    def test_missing_root_and_broken_inputs_exit_2(self):
        missing = self.root / "missing"
        proc = self.run_cli("collect", "--root", str(missing),
                             "--input", "log.txt", "--json")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("discovery failed", proc.stderr)
        proc = self.run_cli("collect", "--root", str(self.root),
                             "--input", "missing.log", "--json")
        self.assertEqual(proc.returncode, 2)
        self.write_input("bad.json", "{broken")
        proc = self.run_cli("collect", "--root", str(self.root),
                             "--issues-file", "bad.json", "--json")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("invalid JSON", proc.stderr)
        self.write_input("bad.xml", "<testsuite><testcase>")
        proc = self.run_cli("collect", "--root", str(self.root),
                             "--input", "bad.xml", "--json")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("invalid JUnit XML", proc.stderr)
        self.write_input("bad-issues.json", '{"not_issues": []}')
        proc = self.run_cli("collect", "--root", str(self.root),
                             "--issues-file", "bad-issues.json", "--json")
        self.assertEqual(proc.returncode, 2)
        proc = self.run_cli("collect", "--root", str(self.root), "--json")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no input sources", proc.stderr)

    def test_cli_text_output(self):
        self.write_input("ci.log", CI_LOG)
        proc = self.run_cli("collect", "--root", str(self.root), "--input", "ci.log")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("discovery: events=4 new=4", proc.stdout)
        self.assertIn(str(self.output), proc.stdout)


if __name__ == "__main__":
    unittest.main()
