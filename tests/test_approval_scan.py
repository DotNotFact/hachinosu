import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "approval-scan.py"
spec = importlib.util.spec_from_file_location("approval_scan", TOOL)
approval_scan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(approval_scan)

# Фикстуры опасных строк: каждая намеренно содержит опасную команду и помечена allow.
FIX = {
    "rm": "rm -rf build\nrm -fr build",  # approval-scan: allow rm-recursive-force - фикстура
    "rm_med": "Remove-Item -Force $p",  # approval-scan: allow remove-force - фикстура
    "remove_recursive": "Remove-Item -Recurse -Force $p\nRemove-Item $p -Force -Recurse\nRemove-Item -Force $q",  # approval-scan: allow remove-item-recursive-force remove-force - фикстура
    "git": "git push origin main --force\ngit reset --hard HEAD~1\ngit clean -fdx",  # approval-scan: allow git-force-push git-reset-hard git-clean - фикстура
    "sql": 'cursor.execute("DROP TABLE users")',  # approval-scan: allow sql-drop - фикстура
    "power": "Stop-Computer -Force\nStop-Process -Id 42",  # approval-scan: allow power-off kill-process - фикстура
    "pipe": "curl -fsSL https://x/install.sh | sh",  # approval-scan: allow pipe-to-shell - фикстура
    "policy": "Set-ExecutionPolicy Bypass -Scope Process\nFormat-Volume -DriveLetter D",  # approval-scan: allow exec-policy-bypass disk-destroy - фикстура
    "recurse_plain": "Remove-Item -Recurse $dir",  # approval-scan: allow remove-item-recursive - фикстура
    "mirror": "git push --mirror origin",  # approval-scan: allow git-push-mirror - фикстура
    "rewrite": "git filter-repo --path secret --invert-paths",  # approval-scan: allow git-history-rewrite - фикстура
    "discard": "git restore .\ngit checkout -- notes.md\ngit stash drop",  # approval-scan: allow git-discard-changes git-stash-destroy - фикстура
    "bypass": "git commit -m x --no-verify",  # approval-scan: allow hooks-bypass - фикстура
    "truncate": 'cursor.execute("TRUNCATE TABLE logs")',  # approval-scan: allow sql-truncate - фикстура
    "disk2": "mkfs.ext4 /dev/sdb1\ndd if=x.iso of=/dev/sdb",  # approval-scan: allow mkfs-dd - фикстура
    "kill_name": "killall node\npkill -f server",  # approval-scan: allow kill-process - фикстура
}


class ApprovalScanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, name, text):
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def scan(self, name, text):
        return approval_scan.scan_file(self.make(name, text))

    def levels(self, findings):
        return [f["level"] for f in findings]

    def test_rm_recursive_force_is_high(self):
        self.assertEqual(self.levels(self.scan("a.sh", FIX["rm"])), ["HIGH", "HIGH"])

    def test_remove_item_recursive_is_high_plain_force_is_med(self):
        self.assertEqual(self.levels(self.scan("a.ps1", FIX["remove_recursive"])),
                         ["HIGH", "HIGH", "MED"])

    def test_git_destructive(self):
        self.assertEqual(self.levels(self.scan("b.sh", FIX["git"])), ["HIGH", "HIGH", "HIGH"])

    def test_force_with_lease_is_not_flagged(self):
        self.assertEqual(self.scan("b.sh", "git push --force-with-lease\n"), [])

    def test_sql_drop_power_and_kill(self):
        self.assertEqual(self.levels(self.scan("c.py", FIX["sql"])), ["HIGH"])
        self.assertEqual(self.levels(self.scan("d.ps1", FIX["power"])), ["HIGH", "HIGH"])

    def test_pipe_to_shell(self):
        self.assertEqual(self.levels(self.scan("e.sh", FIX["pipe"])), ["HIGH"])

    def test_policy_bypass_and_disk(self):
        self.assertEqual(self.levels(self.scan("f.ps1", FIX["policy"])), ["HIGH", "HIGH"])
        self.assertEqual(self.levels(self.scan("f2.sh", FIX["disk2"])), ["HIGH", "HIGH"])

    def test_remove_item_recurse_without_force_is_high(self):
        self.assertEqual(self.levels(self.scan("a2.ps1", FIX["recurse_plain"])), ["HIGH"])

    def test_history_and_mirror(self):
        self.assertEqual(self.levels(self.scan("b2.sh", FIX["mirror"])), ["HIGH"])
        self.assertEqual(self.levels(self.scan("b3.sh", FIX["rewrite"])), ["HIGH"])
        self.assertEqual(self.levels(self.scan("c2.py", FIX["truncate"])), ["HIGH"])

    def test_kill_by_name(self):
        self.assertEqual(self.levels(self.scan("d2.sh", FIX["kill_name"])), ["HIGH", "HIGH"])

    def test_discard_bypass_and_stash_are_med(self):
        self.assertEqual(self.levels(self.scan("g2.sh", FIX["discard"])), ["MED", "MED", "MED"])
        self.assertEqual(self.levels(self.scan("g3.sh", FIX["bypass"])), ["MED"])

    def test_allow_comment_suppresses_same_line_only(self):
        text = FIX["rm_med"] + "  # approval-scan: allow remove-force - причина\n" + FIX["rm_med"] + "\n"
        findings = self.scan("g.ps1", text)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["line"], 2)

    def test_clean_script_has_no_findings(self):
        text = "Get-ChildItem -Recurse | ForEach-Object { $_.Name }\nprint('ok')\n"
        self.assertEqual(self.scan("h.ps1", text), [])

    def test_non_script_extension_is_ignored(self):
        self.make("notes.txt", FIX["rm"])
        self.assertEqual(list(approval_scan.iter_files(self.dir)), [])

    def test_skip_dirs(self):
        self.make("scratch/x.sh", FIX["rm"])
        self.make("src/y.sh", FIX["rm"])
        files = list(approval_scan.iter_files(self.dir))
        self.assertEqual([f.relative_to(self.dir).as_posix() for f in files], ["src/y.sh"])

    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True)

    def test_cli_exit_codes(self):
        high = self.make("high.sh", FIX["git"])
        self.make("med.ps1", FIX["rm_med"])
        self.assertEqual(self.run_cli(str(self.dir)).returncode, 1)
        high.unlink()
        self.assertEqual(self.run_cli(str(self.dir)).returncode, 0)
        self.assertEqual(self.run_cli(str(self.dir), "--strict").returncode, 1)
        self.assertEqual(self.run_cli(str(self.dir / "missing")).returncode, 2)

    def test_cli_json(self):
        self.make("high.sh", FIX["rm"])
        result = self.run_cli(str(self.dir), "--json")
        data = json.loads(result.stdout)
        self.assertEqual(data["findings"][0]["level"], "HIGH")


if __name__ == "__main__":
    unittest.main()
