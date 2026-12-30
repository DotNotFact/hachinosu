import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PWSH = shutil.which("pwsh")
SCRIPT = ROOT / "tools" / "install-hachi.ps1"


class InstallHachiTests(unittest.TestCase):
    @unittest.skipUnless(PWSH, "PowerShell 7 required")
    def test_dry_run_apply_idempotent_and_conflict(self):
        with tempfile.TemporaryDirectory() as work:
            bin_dir = Path(work) / "bin"
            bin_dir.mkdir()
            shim = bin_dir / "hachi.cmd"
            env = dict(os.environ)
            env["Path"] = str(bin_dir) + os.pathsep + env.get("Path", "")

            def run(*args):
                return subprocess.run(
                    [PWSH, "-NoProfile", "-File", str(SCRIPT), "-BinDirectory", str(bin_dir), *args],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    env=env, check=False)

            dry = run()
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertIn("Dry-run", dry.stdout)
            self.assertFalse(shim.exists())

            applied = run("-Apply")
            self.assertEqual(applied.returncode, 0, applied.stderr)
            self.assertTrue(shim.is_file())
            content = shim.read_bytes()
            self.assertIn(str(ROOT / "tools" / "hachi.ps1").encode("ascii"), content)

            again = run("-Apply")
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertIn("Уже установлено", again.stdout)

            shim.write_bytes(b"@echo off\r\necho foreign\r\n")
            conflict = run("-Apply")
            self.assertNotEqual(conflict.returncode, 0)
            self.assertEqual(shim.read_bytes(), b"@echo off\r\necho foreign\r\n")

            forced = run("-Apply", "-Force")
            self.assertEqual(forced.returncode, 0, forced.stderr)
            self.assertEqual(shim.read_bytes(), content)

    @unittest.skipUnless(PWSH, "PowerShell 7 required")
    def test_apply_writes_utf8_shim_for_non_ascii_path(self):
        with tempfile.TemporaryDirectory() as work:
            repo = Path(work).resolve() / "репозиторий"
            tools = repo / "tools"
            tools.mkdir(parents=True)
            installer = tools / "install-hachi.ps1"
            shutil.copyfile(SCRIPT, installer)
            shutil.copyfile(ROOT / "tools" / "hachi.ps1", tools / "hachi.ps1")
            bin_dir = Path(work) / "bin"
            bin_dir.mkdir()
            env = dict(os.environ)
            env["Path"] = str(bin_dir) + os.pathsep + env.get("Path", "")

            def run(*args):
                return subprocess.run(
                    [PWSH, "-NoProfile", "-File", str(installer), "-BinDirectory", str(bin_dir), *args],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    env=env, check=False)

            applied = run("-Apply")
            self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
            shim = bin_dir / "hachi.cmd"
            content = shim.read_bytes()
            self.assertFalse(content.startswith(b"\xef\xbb\xbf"))
            target = str(tools / "hachi.ps1")
            self.assertIn(target.encode("utf-8"), content)
            self.assertIn(target, content.decode("utf-8"))
            self.assertNotIn(b"????", content)

            again = run("-Apply")
            self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
            self.assertIn("Уже установлено", again.stdout)

    @unittest.skipUnless(PWSH, "PowerShell 7 required")
    def test_missing_bin_directory_in_path_fails(self):
        with tempfile.TemporaryDirectory() as work:
            bin_dir = Path(work) / "not-on-path"
            env = dict(os.environ)
            env["Path"] = os.pathsep.join(
                entry for entry in env.get("Path", "").split(os.pathsep)
                if entry and Path(entry).resolve() != bin_dir.resolve()
            )
            proc = subprocess.run(
                [PWSH, "-NoProfile", "-File", str(SCRIPT), "-BinDirectory", str(bin_dir), "-Apply"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                env=env, check=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("PATH", proc.stdout + proc.stderr)
            self.assertFalse((bin_dir / "hachi.cmd").exists())

    @unittest.skipUnless(PWSH, "PowerShell 7 required")
    def test_missing_target_hachi_ps1_fails(self):
        with tempfile.TemporaryDirectory() as work:
            repo = Path(work) / "repo"
            tools = repo / "tools"
            tools.mkdir(parents=True)
            installer = tools / "install-hachi.ps1"
            shutil.copyfile(SCRIPT, installer)
            bin_dir = Path(work) / "bin"
            bin_dir.mkdir()
            env = dict(os.environ)
            env["Path"] = str(bin_dir) + os.pathsep + env.get("Path", "")
            proc = subprocess.run(
                [PWSH, "-NoProfile", "-File", str(installer), "-BinDirectory", str(bin_dir), "-Apply"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                env=env, check=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("hachi.ps1", proc.stdout + proc.stderr)
            self.assertFalse((bin_dir / "hachi.cmd").exists())


if __name__ == "__main__":
    unittest.main()
