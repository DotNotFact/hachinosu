import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import harness_profile


class HarnessProfileTests(unittest.TestCase):
    def test_confirmed_risks_select_resources_without_weakening_guards(self):
        lean = harness_profile.recommend("frontier", ["rust", "cli", "rust"])
        guided = harness_profile.recommend("local", ["cli", "rust"])
        self.assertEqual(lean["project_spec"], {"risks": ["cli", "rust"]})
        self.assertIn("rust-testing", lean["available_skills"])
        self.assertNotIn("frontend-design", lean["available_skills"])
        self.assertEqual(lean["profile"]["name"], "minimal")
        self.assertEqual(guided["profile"]["name"], "guided")
        for item in (lean, guided):
            self.assertEqual(item["profile"]["hard_guarantees"], harness_profile.HARD_GUARANTEES)
            self.assertEqual(item["model_calls"], 0)

    def test_escalation_is_local_to_this_recommendation(self):
        report = harness_profile.recommend("frontier", ["security"], 2)
        self.assertEqual(report["next"], "reproduce-and-review")
        self.assertEqual(report["profile"]["reviewers"], "independent-before-apply")
        self.assertEqual(harness_profile.show("guided")["reviewers"], "step-acceptance")
        with self.assertRaises(ValueError):
            harness_profile.recommend("frontier", ["unknown"])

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
