import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "style_gate.py"
GIT = shutil.which("git")


def _git_env():
    blocked = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX",
               "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"}
    return {k: v for k, v in os.environ.items() if k.upper() not in blocked}


@unittest.skipUnless(GIT, "git required")
class StyleGateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

        def git(*args):
            proc = subprocess.run([GIT, *args], cwd=self.root, capture_output=True,
                                   text=True, encoding="utf-8", check=True, env=_git_env())
            return proc.stdout

        self.git = git
        git("init", "-q")
        git("config", "user.email", "test@localhost")
        git("config", "user.name", "Test")
        (self.root / "tools").mkdir()
        (self.root / "tools" / "base.py").write_text("value = 1\n", encoding="utf-8")
        (self.root / "legacy.py").write_text("value = 1\n# TODO legacy\n", encoding="utf-8")
        (self.root / "src").mkdir()
        (self.root / "src" / "base.ts").write_text("const value = 1;\n", encoding="utf-8")
        git("add", ".")
        git("commit", "-q", "-m", "base")
        self.base = git("rev-parse", "HEAD").strip()

    def run_tool(self, *extra, cwd=None, base="default"):
        command = [sys.executable, "-B", "-X", "utf8", str(TOOL),
                   "--root", str(self.root)]
        if base == "default":
            command += ["--base", self.base]
        elif base is not None:
            command += ["--base", base]
        command += list(extra)
        return subprocess.run(
            command, cwd=cwd or self.root, capture_output=True, text=True,
            encoding="utf-8", check=False)

    def test_clean_diff_passes(self):
        (self.root / "tools" / "base.py").write_text("value = 2\n", encoding="utf-8")
        proc = self.run_tool("--json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["findings"], [])
        self.assertEqual(data["base"], self.base)
        self.assertGreater(data["scanned_files"], 0)

    def test_detects_rules_in_added_and_existing_code(self):
        (self.root / "app.py").write_text(
            "\n".join([
                "try:",
                "    value = 1",
                "except Exception: pass",
                "try:",
                "    other = 1",
                "except ValueError:",
                "    pass",
                "# TODO fix me",
            ]) + "\n", encoding="utf-8")
        (self.root / "ui.tsx").write_text(
            "export const a = value as unknown as string;\n"
            "try { work(); } catch (error) {}\n", encoding="utf-8")
        (self.root / "widget.js").write_text(
            "try { work(); } catch { // ignore\n}\n", encoding="utf-8")
        (self.root / "script.ps1").write_text(
            "try { $x = 1 } catch {}\n", encoding="utf-8")
        (self.root / "types.js").write_text(
            "const a = value as unknown;\n", encoding="utf-8")
        (self.root / "untracked.py").write_text("# FIXME later\n", encoding="utf-8")
        proc = self.run_tool("--json")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        findings = json.loads(proc.stdout)["findings"]
        keys = {(f["rule"], f["path"], f["line"]) for f in findings}
        self.assertIn(("empty-catch", "app.py", 3), keys)
        self.assertIn(("empty-catch", "app.py", 6), keys)
        self.assertIn(("todo-in-new-code", "app.py", 8), keys)
        self.assertIn(("as-unknown", "ui.tsx", 1), keys)
        self.assertIn(("empty-catch", "ui.tsx", 2), keys)
        self.assertIn(("empty-catch", "widget.js", 1), keys)
        self.assertIn(("empty-catch", "script.ps1", 1), keys)
        self.assertIn(("todo-in-new-code", "untracked.py", 1), keys)
        self.assertNotIn(("as-unknown", "types.js", 1), keys)
        self.assertFalse(any(f["path"] == "legacy.py" for f in findings))
        for finding in findings:
            self.assertTrue({"rule", "path", "line", "text"} <= set(finding))

    def test_baseline_update_check_and_new_violation(self):
        (self.root / "app.py").write_text(
            "try:\n    x = 1\nexcept Exception: pass\n", encoding="utf-8")
        (self.root / "ui.ts").write_text(
            "const x = value as unknown;\n", encoding="utf-8")
        baseline = self.root / "tools" / "style-baseline.json"
        proc = self.run_tool("--update-baseline", "--json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("review", proc.stderr.lower())
        self.assertIn("--update-baseline", proc.stderr)
        data = json.loads(baseline.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["entries"],
                         ["as-unknown:ui.ts:1", "empty-catch:app.py:3"])
        self.assertNotIn(b"\r", baseline.read_bytes())
        proc = self.run_tool("--json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["findings"], [])
        self.assertEqual(result["suppressed"], 2)
        self.assertEqual(result["baseline_entries"], 2)
        (self.root / "app.py").write_text(
            "try:\n    x = 1\nexcept Exception: pass\nexcept KeyError: pass\n",
            encoding="utf-8")
        proc = self.run_tool("--json")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        findings = json.loads(proc.stdout)["findings"]
        self.assertEqual(
            [(f["rule"], f["path"], f["line"]) for f in findings],
            [("empty-catch", "app.py", 4)])

    def test_inline_and_file_waivers(self):
        (self.root / "app.py").write_text(
            "try:\n    x = 1\nexcept Exception: pass  # style-gate: allow empty-catch - best effort\n",
            encoding="utf-8")
        (self.root / "app2.py").write_text(
            "try:\n    x = 1\nexcept Exception:  # style-gate: allow empty-catch - legacy\n    pass\n",
            encoding="utf-8")
        (self.root / "widget.js").write_text(
            "// style-gate: allow empty-catch - best effort cleanup\n"
            "try { work(); } catch {}\n", encoding="utf-8")
        (self.root / "app3.py").write_text(
            "try:\n    x = 1\nexcept Exception: pass\n", encoding="utf-8")
        proc = self.run_tool("--json")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        findings = json.loads(proc.stdout)["findings"]
        self.assertEqual([(f["path"], f["line"]) for f in findings],
                         [("app3.py", 3)])
        waivers = self.root / "waivers.json"
        waivers.write_text(json.dumps(["empty-catch:app3.py:3"]),
                            encoding="utf-8")
        proc = self.run_tool("--waivers", str(waivers), "--json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["findings"], [])
        self.assertEqual(result["suppressed"], 4)

    def test_exit_codes_and_errors(self):
        proc = self.run_tool("--json", base="not-a-commit")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn("gate error", proc.stderr)
        missing = self.root / "missing-baseline.json"
        proc = self.run_tool("--baseline", str(missing))
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        bad_baseline = self.root / "bad-baseline.json"
        for payload in ("not json", "{}", '{"entries": [1]}', "null"):
            with self.subTest(baseline=payload):
                bad_baseline.write_text(payload, encoding="utf-8")
                proc = self.run_tool("--baseline", str(bad_baseline))
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertIn("gate error", proc.stderr)
        bad_waivers = self.root / "bad-waivers.json"
        for payload in ("not json", "{}", "[1]", '[""]'):
            with self.subTest(waivers=payload):
                bad_waivers.write_text(payload, encoding="utf-8")
                proc = self.run_tool("--waivers", str(bad_waivers))
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertIn("gate error", proc.stderr)
        proc = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(TOOL),
             "--root", str(self.root / "missing-root")],
            cwd=self.root, capture_output=True, text=True,
            encoding="utf-8", check=False)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("gate error", proc.stderr)

    def test_text_output_for_findings_and_clean_tree(self):
        proc = self.run_tool()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("style-gate: файлов", proc.stdout)
        self.assertIn("находок 0", proc.stdout)
        (self.root / "app.py").write_text(
            "try:\n    x = 1\nexcept Exception: pass\n", encoding="utf-8")
        proc = self.run_tool()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("app.py:3: empty-catch:", proc.stdout)
        self.assertIn("находок 1", proc.stdout)

    def test_own_source_and_tests_are_not_flagged(self):
        (self.root / "tools" / "style_gate.py").write_text(
            (ROOT / "tools" / "style_gate.py").read_text(encoding="utf-8"),
            encoding="utf-8")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_style_gate.py").write_text(
            (ROOT / "tests" / "test_style_gate.py").read_text(encoding="utf-8"),
            encoding="utf-8")
        (self.root / "real_problem.py").write_text(
            "value = 1\n# TODO fix\n", encoding="utf-8")
        proc = self.run_tool("--json")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        findings = json.loads(proc.stdout)["findings"]
        self.assertEqual(
            [(f["rule"], f["path"], f["line"]) for f in findings],
            [("todo-in-new-code", "real_problem.py", 2)])


class StyleGateNoGitTests(unittest.TestCase):
    def test_no_git_scans_all_files_and_rejects_explicit_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "app.py").write_text(
                "try:\n    x = 1\nexcept Exception: pass\n# TODO fix\n",
                encoding="utf-8")
            env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(root.parent))
            proc = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(TOOL),
                 "--root", str(root), "--json"],
                cwd=root, capture_output=True, text=True,
                encoding="utf-8", check=False, env=env)
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            rules = {f["rule"] for f in json.loads(proc.stdout)["findings"]}
            self.assertEqual(rules, {"empty-catch", "todo-in-new-code"})
            proc = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(TOOL),
                 "--root", str(root), "--base", "HEAD", "--json"],
                cwd=root, capture_output=True, text=True,
                encoding="utf-8", check=False, env=env)
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            proc = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(TOOL),
                 "--root", str(root), "--base", "not-a-commit"],
                cwd=root, capture_output=True, text=True,
                encoding="utf-8", check=False, env=env)
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("gate error", proc.stderr)


if __name__ == "__main__":
    unittest.main()
