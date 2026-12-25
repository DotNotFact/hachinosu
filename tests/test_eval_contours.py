import contextlib
import io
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
import eval_contours

FAKE_EVAL_RUN = '''import json
import sys
import time
from pathlib import Path

root = Path(__file__).resolve().parents[1]
args = sys.argv[1:]
with (root / "invocations.jsonl").open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args, ensure_ascii=False) + "\\n")
skill = args[0] if args else ""
repeat = args[args.index("--repeat") + 1] if "--repeat" in args else "1"
print(f"attempts per case: {repeat}")
print(f"skill: {skill}")
print("кейсов: 2")
fail_file = root / "fail-skill.txt"
if fail_file.is_file() and fail_file.read_text(encoding="utf-8").strip() == skill:
    print("planned failure", file=sys.stderr)
    sys.exit(1)
if skill == "slow":
    time.sleep(10)
sys.exit(0)
'''
EVALS_MD = """# Evals: {skill}

### Кейс 1: проверка
**prompt:** «Сделай X.»
**expected:**
- [ ] Пункт A
**fail-признаки:**
- Сделал Y
"""


def run_cli(*args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = eval_contours.main(list(args))
    return code, out.getvalue(), err.getvalue()


def git(root, *args):
    proc = subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=Test",
         "-c", "user.email=tester@localhost", *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        shell=False, check=False, env=eval_contours._git_env(),
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stdout + proc.stderr)
    return proc


def make_repo(root, skills=("alpha", "beta"), with_git=True):
    for skill in skills:
        folder = root / "skills" / skill
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_text(
            f"---\nname: {skill}\ndescription: demo\n---\n", encoding="utf-8")
        (folder / "evals.md").write_text(EVALS_MD.format(skill=skill), encoding="utf-8")
    tools = root / "tools"
    tools.mkdir(parents=True, exist_ok=True)
    (tools / "eval-run.py").write_text(FAKE_EVAL_RUN, encoding="utf-8")
    if with_git:
        git(root, "init", "-q")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "initial")


def invocations(root):
    path = root / "invocations.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


class EvalContoursTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(shutil.which("git"), "git required for contour tests")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_fast_selects_changed_and_untracked_skills(self):
        root = Path(self.tmp.name) / "repo"
        root.mkdir()
        make_repo(root)
        (root / "skills" / "beta" / "SKILL.md").write_text(
            "---\nname: beta\ndescription: changed\n---\n", encoding="utf-8")
        gamma = root / "skills" / "gamma"
        gamma.mkdir()
        (gamma / "SKILL.md").write_text("---\nname: gamma\ndescription: new\n---\n",
                                         encoding="utf-8")
        (gamma / "evals.md").write_text(EVALS_MD.format(skill="gamma"), encoding="utf-8")
        code, out, err = run_cli("--mode", "fast", "--root", str(root), "--json")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["mode"], "fast")
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["exit_code"], 0)
        self.assertEqual(report["selection"]["source"], "changed_skills")
        self.assertFalse(report["selection"]["fallback"])
        self.assertIsNone(report["selection"]["reason"])
        self.assertEqual(report["selection"]["skills"], ["beta", "gamma"])
        self.assertIn("skills/beta/SKILL.md", report["selection"]["changed_files"])
        self.assertIn("skills/gamma/SKILL.md", report["selection"]["changed_files"])
        self.assertEqual(report["summary"]["skills_total"], 2)
        self.assertEqual(report["summary"]["skills_passed"], 2)
        self.assertEqual(report["summary"]["skills_failed"], 0)
        self.assertEqual(report["summary"]["cases_total"], 4)
        self.assertEqual([row["skill"] for row in report["results"]], ["beta", "gamma"])
        for row in report["results"]:
            self.assertTrue(row["passed"])
            self.assertEqual(row["returncode"], 0)
            self.assertEqual(row["cases"], 2)
            self.assertIn("--repeat", row["command"])
            self.assertEqual(row["command"][row["command"].index("--repeat") + 1], "1")
            self.assertNotIn("--min-passes", row["command"])
            self.assertNotIn("--run", row["command"])
        report_file = root / "state" / "audits" / "eval-contours-fast.json"
        self.assertTrue(report_file.is_file())
        self.assertEqual(json.loads(report_file.read_text(encoding="utf-8")), report)
        calls = invocations(root)
        self.assertEqual(len(calls), 2)
        self.assertEqual([call[0] for call in calls], ["beta", "gamma"])
        for call in calls:
            self.assertIn("--repeat", call)
            self.assertNotIn("--run", call)

    def test_full_uses_all_skills_repeat3_min_passes3(self):
        root = Path(self.tmp.name) / "repo"
        root.mkdir()
        make_repo(root)
        code, out, err = run_cli("--mode", "full", "--root", str(root), "--json")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["mode"], "full")
        self.assertEqual(report["selection"]["source"], "all")
        self.assertFalse(report["selection"]["fallback"])
        self.assertEqual(report["selection"]["skills"], ["alpha", "beta"])
        self.assertEqual(report["params"]["repeat"], 3)
        self.assertEqual(report["params"]["min_passes"], 3)
        self.assertEqual(report["params"]["effective_min_passes"], 3)
        self.assertEqual(report["summary"]["skills_total"], 2)
        for row in report["results"]:
            repeat = row["command"].index("--repeat")
            self.assertEqual(row["command"][repeat + 1], "3")
            min_passes = row["command"].index("--min-passes")
            self.assertEqual(row["command"][min_passes + 1], "3")
            self.assertEqual(row["attempts_per_case"], 3)
        report_file = root / "state" / "audits" / "eval-contours-full.json"
        self.assertTrue(report_file.is_file())
        self.assertEqual(len(invocations(root)), 2)

    def test_fast_falls_back_when_no_changes(self):
        root = Path(self.tmp.name) / "repo"
        root.mkdir()
        make_repo(root)
        code, out, err = run_cli("--mode", "fast", "--root", str(root), "--json")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["selection"]["source"], "fallback_all")
        self.assertTrue(report["selection"]["fallback"])
        self.assertIn("no changes", report["selection"]["reason"])
        self.assertIn("fallback", report["selection"]["reason"])
        self.assertEqual(report["selection"]["skills"], ["alpha", "beta"])

    def test_fast_falls_back_without_git(self):
        root = Path(self.tmp.name) / "plain"
        root.mkdir()
        make_repo(root, with_git=False)
        with mock.patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(root.parent)}):
            code, out, err = run_cli("--mode", "fast", "--root", str(root), "--json")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["selection"]["source"], "fallback_all")
        self.assertTrue(report["selection"]["fallback"])
        self.assertIn("not a git repository", report["selection"]["reason"])
        self.assertEqual(report["selection"]["skills"], ["alpha", "beta"])

    def test_changed_skills_override_and_positional_mode(self):
        root = Path(self.tmp.name) / "repo"
        root.mkdir()
        make_repo(root)
        code, out, err = run_cli("fast", "--root", str(root),
                                  "--changed-skills", "beta", "--json")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["mode"], "fast")
        self.assertEqual(report["selection"]["source"], "changed_skills_override")
        self.assertEqual(report["selection"]["skills"], ["beta"])
        self.assertEqual(len(report["results"]), 1)
        self.assertEqual(invocations(root), [["beta", "--repeat", "1"]])
        code, out, err = run_cli("fast", "--root", str(root),
                                  "--changed-skills", "nope", "--json")
        self.assertEqual(code, 2)
        self.assertIn("unknown skill", err)
        self.assertEqual(invocations(root), [["beta", "--repeat", "1"]])

    def test_failed_skill_returns_1_and_writes_report(self):
        root = Path(self.tmp.name) / "repo"
        root.mkdir()
        make_repo(root)
        (root / "fail-skill.txt").write_text("beta", encoding="utf-8")
        code, out, err = run_cli("--mode", "fast", "--root", str(root), "--json")
        self.assertEqual(code, 1, err)
        report = json.loads(out)
        self.assertEqual(report["exit_code"], 1)
        self.assertEqual(report["summary"]["skills_total"], 2)
        self.assertEqual(report["summary"]["skills_passed"], 1)
        self.assertEqual(report["summary"]["skills_failed"], 1)
        self.assertEqual(report["summary"]["failed_skills"], ["beta"])
        self.assertEqual(report["summary"]["reasons"],
                         [{"skill": "beta", "reason": "exit code 1"}])
        by_skill = {row["skill"]: row for row in report["results"]}
        self.assertTrue(by_skill["alpha"]["passed"])
        self.assertFalse(by_skill["beta"]["passed"])
        self.assertEqual(by_skill["beta"]["returncode"], 1)
        self.assertIn("planned failure", by_skill["beta"]["stderr"])
        report_file = root / "state" / "audits" / "eval-contours-fast.json"
        self.assertEqual(json.loads(report_file.read_text(encoding="utf-8"))["exit_code"], 1)
        code, out, err = run_cli("--mode", "fast", "--root", str(root))
        self.assertEqual(code, 1)
        self.assertIn("FAIL beta", out)

    def test_timeout_per_skill_call(self):
        root = Path(self.tmp.name) / "repo"
        root.mkdir()
        make_repo(root, skills=("alpha", "slow"))
        code, out, err = run_cli(
            "--mode", "fast", "--root", str(root), "--changed-skills", "slow",
            "--timeout", "0.5", "--json")
        self.assertEqual(code, 1, err)
        report = json.loads(out)
        row = report["results"][0]
        self.assertEqual(row["skill"], "slow")
        self.assertTrue(row["timed_out"])
        self.assertFalse(row["passed"])
        self.assertIsNone(row["returncode"])
        self.assertIn("timeout after 0.5s", row["reason"])
        self.assertLess(row["seconds"], 8.0)

    def test_input_errors_return_2(self):
        missing = Path(self.tmp.name) / "missing"
        code, out, err = run_cli("--mode", "fast", "--root", str(missing), "--json")
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("root not found", err)
        root = Path(self.tmp.name) / "repo"
        root.mkdir()
        make_repo(root)
        code, out, err = run_cli("--mode", "fast", "--root", str(root),
                                  "--base", "no-such-ref", "--json")
        self.assertEqual(code, 2)
        self.assertIn("git diff failed", err)
        code, out, err = run_cli("--mode", "full", "--root", str(root),
                                  "--changed-skills", "alpha", "--json")
        self.assertEqual(code, 2)
        self.assertIn("--changed-skills", err)
        code, out, err = run_cli("--mode", "fast", "--root", str(root),
                                  "--run", "--json")
        self.assertEqual(code, 2)
        self.assertIn("--model", err)
        code, out, err = run_cli("--root", str(root), "--json")
        self.assertEqual(code, 2)
        self.assertIn("mode required", err)
        plain = Path(self.tmp.name) / "no-eval-run"
        (plain / "skills" / "alpha").mkdir(parents=True)
        (plain / "skills" / "alpha" / "SKILL.md").write_text("x", encoding="utf-8")
        code, out, err = run_cli("--mode", "full", "--root", str(plain), "--json")
        self.assertEqual(code, 2)
        self.assertIn("eval-run.py not found", err)

    def test_real_eval_run_dry_run_on_two_skills(self):
        output = Path(self.tmp.name) / "real-report.json"
        code, out, err = run_cli(
            "fast", "--root", str(ROOT), "--changed-skills", "handoff,review",
            "--output", str(output), "--json")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["selection"]["source"], "changed_skills_override")
        self.assertEqual(report["selection"]["skills"], ["handoff", "review"])
        self.assertEqual(report["summary"]["skills_total"], 2)
        self.assertEqual(report["summary"]["skills_passed"], 2)
        self.assertEqual(report["summary"]["skills_failed"], 0)
        for row in report["results"]:
            self.assertEqual(row["returncode"], 0, row["stdout"] + row["stderr"])
            self.assertTrue(row["passed"])
            self.assertIn("Dry-run", row["stdout"])
            self.assertEqual(row["attempts_per_case"], 1)
            self.assertIsInstance(row["cases"], int)
            self.assertGreater(row["cases"], 0)
            self.assertNotIn("--run", row["command"])
        self.assertTrue(output.is_file())
        self.assertEqual(json.loads(output.read_text(encoding="utf-8")), report)


if __name__ == "__main__":
    unittest.main()
