import importlib.util
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "tools" / "compaction.py"
spec = importlib.util.spec_from_file_location("compaction", TOOL)
compaction = importlib.util.module_from_spec(spec)
spec.loader.exec_module(compaction)


class CompactionTest(unittest.TestCase):
    def test_threshold_reserve_wins_when_smaller(self):
        self.assertEqual(compaction.threshold(1000, 900), 100)

    def test_threshold_85_percent_wins(self):
        self.assertEqual(compaction.threshold(1000, 100), 850)

    def test_pair_boundary(self):
        messages = [
            {"content": "u"},
            {"tool_calls": ["t1"]},
            {"tool_call_id": "t1", "content": "r"},
            {"content": "a"},
        ]
        self.assertTrue(compaction.is_pair_boundary(messages, 0))
        self.assertTrue(compaction.is_pair_boundary(messages, 1))
        self.assertFalse(compaction.is_pair_boundary(messages, 2))
        self.assertTrue(compaction.is_pair_boundary(messages, 3))
        self.assertTrue(compaction.is_pair_boundary(messages, 4))

    def test_choose_cut_steps_back_from_pair(self):
        messages = [
            {"content": "x" * 400},
            {"tool_calls": ["t1"]},
            {"tool_call_id": "t1", "content": "y" * 200},
            {"content": "z" * 4},
        ]
        budget = compaction.estimate_tokens(str(messages[3])) + compaction.estimate_tokens(str(messages[2]))
        self.assertEqual(compaction.choose_cut(messages, budget), 1)

    def test_choose_cut_respects_budget(self):
        messages = [{"content": "x" * 400}] * 5
        self.assertEqual(compaction.choose_cut(messages, 250), 3)

    def test_render_checkpoint_fixed_order_and_empty(self):
        text = compaction.render_checkpoint({"Goal": "g", "Done": ["a", "b"]})
        lines = text.splitlines()
        self.assertEqual(lines[0], "## Goal")
        self.assertIn("g", lines)
        self.assertIn("## Pending asks", lines)
        self.assertIn("- (пусто)", lines)
        self.assertLess(text.index("## Goal"), text.index("## Done"))
        self.assertLess(text.index("## Done"), text.index("## Unverified"))


if __name__ == "__main__":
    unittest.main()
