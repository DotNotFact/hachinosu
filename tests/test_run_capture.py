import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import run_capture


class RunCaptureTests(unittest.TestCase):
    def test_full_output_saved_and_preview_bounded(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            code = "import sys\nfor i in range(40): print(f'line-{i}')\nprint('err-line', file=sys.stderr)"
            result = run_capture.run_capture(
                [sys.executable, "-c", code], root, root=root, preview_lines=3,
                output_dir=root / "outputs")
            saved = Path(result["path"]).read_text(encoding="utf-8")
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(result["timed_out"], False)
            self.assertIn("line-0", saved)
            self.assertIn("line-39", saved)
            self.assertIn("err-line", saved)
            self.assertIn("line-0", result["preview"])
            self.assertIn("line-39", result["preview"])
            self.assertIn("lines omitted", result["preview"])
            self.assertNotIn("line-20", result["preview"])
            self.assertTrue(str(Path(result["path"])).startswith(str(root / "outputs")))

    def test_exit_code_and_timeout_are_propagated(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            failed = run_capture.run_capture(
                [sys.executable, "-c", "import sys; sys.exit(7)"], root, root=root)
            self.assertEqual(failed["exit_code"], 7)
            timed = run_capture.run_capture(
                [sys.executable, "-c", "import time; time.sleep(5)"], root, root=root,
                timeout=0.2)
            self.assertEqual(timed["exit_code"], 124)
            self.assertEqual(timed["timed_out"], True)

    def test_arguments_with_shell_metacharacters_are_literal(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            result = run_capture.run_capture(
                [sys.executable, "-c", "import sys; print(sys.argv[1])", "a; echo hacked & b"],
                root, root=root)
            self.assertEqual(result["exit_code"], 0)
            self.assertIn("a; echo hacked & b", result["preview"])
            self.assertNotIn("hacked\n", result["preview"].replace("a; echo hacked & b", ""))

    def test_cli_exit_and_preview(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            proc = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(ROOT / "tools" / "run_capture.py"),
                 "--cwd", str(root), "--root", str(root), "--output-dir", str(root / "out"),
                 "--", sys.executable, "-c", "print('hi')"],
                capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("exit=0", proc.stdout)
            self.assertIn("hi", proc.stdout)
            self.assertEqual(len(list((root / "out").glob("*.log"))), 1)

    def test_max_bytes_marks_truncation(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            result = run_capture.run_capture(
                [sys.executable, "-c", "print('x' * 5000)"], root, root=root,
                max_bytes=200)
            self.assertTrue(result["truncated"])
            saved = Path(result["path"]).read_text(encoding="utf-8")
            self.assertIn("truncated:", saved)


if __name__ == "__main__":
    unittest.main()
