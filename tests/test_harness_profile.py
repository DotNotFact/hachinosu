import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import harness_profile


class HarnessProfileTests(unittest.TestCase):
    def test_profiles_have_all_hard_guarantees(self):
        expected = {"approvals", "no_secret_reads", "verify_required", "sandbox_required"}
        for name in ("minimal", "guided"):
            profile = harness_profile.show(name)
            self.assertEqual(set(profile["hard_guarantees"]), expected)
            self.assertTrue(all(value is True for value in profile["hard_guarantees"].values()))

    def test_validate_rejects_disabled_guarantee(self):
        profile = json.loads(json.dumps(harness_profile.PROFILES["minimal"]))
        profile["hard_guarantees"]["approvals"] = False
        with self.assertRaises(ValueError):
            harness_profile.validate(profile)
        with self.assertRaises(ValueError):
            harness_profile.show("unknown")

    def test_cli_and_json(self):
        proc = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(ROOT / "tools" / "harness_profile.py"),
             "show", "guided", "--json"],
            capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["name"], "guided")
        bad = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(ROOT / "tools" / "harness_profile.py"),
             "show", "unknown"],
            capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(bad.returncode, 2)
        self.assertIn("unknown profile", bad.stderr)


if __name__ == "__main__":
    unittest.main()
