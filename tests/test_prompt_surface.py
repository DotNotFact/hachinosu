import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "prompt_surface.py"
GOLDEN = ROOT / "tests" / "golden" / "prompt-surface.sha256"
sys.path.insert(0, str(ROOT / "tools"))
import prompt_surface


class PromptSurfaceTests(unittest.TestCase):
    def test_golden_matches_current_code_from_root_and_other_cwd(self):
        for cwd in (ROOT, Path(tempfile.gettempdir())):
            with self.subTest(cwd=str(cwd)):
                proc = subprocess.run(
                    [sys.executable, "-B", "-X", "utf8", str(TOOL), "--check"],
                    cwd=cwd, capture_output=True, text=True,
                    encoding="utf-8", check=False)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("in sync", proc.stdout)
                self.assertIn("6 surfaces", proc.stdout)

    def test_render_is_deterministic_and_covers_surfaces(self):
        first = prompt_surface.render_surfaces()
        second = prompt_surface.render_surfaces()
        self.assertEqual(first, second)
        self.assertEqual(tuple(first), prompt_surface.SURFACES)
        hashes = prompt_surface.digests(first)
        expected = prompt_surface.parse_golden(
            GOLDEN.read_text(encoding="utf-8"))
        self.assertEqual(hashes, expected)
        self.assertTrue(all(len(value) == 64 for value in hashes.values()))
        self.assertIn("Hachinosu deterministic checkpoint",
                      first["compaction.hook_summary"])
        self.assertIn("Return ONLY replacement Python code",
                      first["development.draft"])
        self.assertIn("грейдер", first["eval-run.judge_prompt"])
        self.assertIn("Враждебный ревьюер",
                      first["perpetual.lane_reviewer"])
        self.assertIn("Выбирай короткие",
                      first["pipeline.INSTRUCTIONS"])
        self.assertIn("adversarial review", first["pipeline.TEAMS"])

    def test_monkeypatched_surface_is_detected_without_source_edits(self):
        pipeline = prompt_surface.tool_module("pipeline.py")
        golden = prompt_surface.parse_golden(
            GOLDEN.read_text(encoding="utf-8"))
        with mock.patch.object(pipeline, "INSTRUCTIONS",
                                ("Изменённая инструкция",)):
            surfaces = prompt_surface.render_surfaces()
            hashes = prompt_surface.digests(surfaces)
            self.assertNotEqual(hashes["pipeline.INSTRUCTIONS"],
                                golden["pipeline.INSTRUCTIONS"])
            output = io.StringIO()
            with redirect_stdout(output), redirect_stderr(output):
                code = prompt_surface.main(["--check"])
            self.assertEqual(code, 1)
            text = output.getvalue()
            self.assertIn("pipeline.INSTRUCTIONS", text)
            self.assertIn("prompt_surface.py --update", text)
            self.assertIn("review", text.lower())

    def test_update_and_check_with_temporary_golden(self):
        with tempfile.TemporaryDirectory() as tmp:
            golden = Path(tmp) / "prompt-surface.sha256"
            lines = GOLDEN.read_text(encoding="utf-8").splitlines()
            prefix, name = lines[0].split("  ", 1)
            lines[0] = ("0" * 64) + "  " + name
            golden.write_text("\n".join(lines) + "\n", encoding="utf-8")
            before = GOLDEN.read_bytes()
            proc = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(TOOL),
                 "--check", "--golden", str(golden)],
                cwd=ROOT, capture_output=True, text=True,
                encoding="utf-8", check=False)
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn(name, proc.stdout)
            self.assertIn("--update", proc.stdout)
            self.assertIn("review", proc.stdout.lower())
            proc = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(TOOL),
                 "--update", "--golden", str(golden)],
                cwd=ROOT, capture_output=True, text=True,
                encoding="utf-8", check=False)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("review", proc.stderr.lower())
            self.assertIn("--check", proc.stderr)
            proc = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(TOOL),
                 "--check", "--golden", str(golden)],
                cwd=ROOT, capture_output=True, text=True,
                encoding="utf-8", check=False)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(golden.read_text(encoding="utf-8"),
                             GOLDEN.read_text(encoding="utf-8"))
            self.assertNotIn(b"\r", golden.read_bytes())
            self.assertEqual(GOLDEN.read_bytes(), before)

    def test_missing_and_malformed_golden_exit_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.sha256"
            proc = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(TOOL),
                 "--check", "--golden", str(missing)],
                cwd=ROOT, capture_output=True, text=True,
                encoding="utf-8", check=False)
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)
            self.assertIn("prompt-surface failed", proc.stderr)
            bad = Path(tmp) / "bad.sha256"
            payloads = (
                "not-a-hash  pipeline.INSTRUCTIONS\n",
                "",
                ("a" * 64 + "  a\n") * 2,
            )
            for payload in payloads:
                with self.subTest(payload=payload[:40]):
                    bad.write_text(payload, encoding="utf-8")
                    proc = subprocess.run(
                        [sys.executable, "-B", "-X", "utf8", str(TOOL),
                         "--check", "--golden", str(bad)],
                        cwd=ROOT, capture_output=True, text=True,
                        encoding="utf-8", check=False)
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                    self.assertNotIn("Traceback", proc.stderr)
                    self.assertIn("prompt-surface failed", proc.stderr)

    def test_missing_and_stale_surface_are_reported(self):
        lines = GOLDEN.read_text(encoding="utf-8").splitlines()
        with tempfile.TemporaryDirectory() as tmp:
            partial = Path(tmp) / "partial.sha256"
            partial.write_text("\n".join(lines[1:]) + "\n", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(TOOL),
                 "--check", "--golden", str(partial)],
                cwd=ROOT, capture_output=True, text=True,
                encoding="utf-8", check=False)
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("missing in golden:", proc.stdout)
            stale = Path(tmp) / "stale.sha256"
            stale.write_text(
                "\n".join(lines) + "\n" + ("0" * 64) + "  obsolete.surface\n",
                encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(TOOL),
                 "--check", "--golden", str(stale)],
                cwd=ROOT, capture_output=True, text=True,
                encoding="utf-8", check=False)
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("stale in golden:", proc.stdout)

    def test_json_output_lists_all_surfaces(self):
        proc = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(TOOL), "--json"],
            cwd=ROOT, capture_output=True, text=True,
            encoding="utf-8", check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(set(data["surfaces"]), set(prompt_surface.SURFACES))
        self.assertEqual(set(data["preview"]), set(prompt_surface.SURFACES))
        expected = prompt_surface.parse_golden(
            GOLDEN.read_text(encoding="utf-8"))
        self.assertEqual(data["surfaces"], expected)


if __name__ == "__main__":
    unittest.main()
