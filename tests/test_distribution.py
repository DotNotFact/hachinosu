from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class DistributionTest(unittest.TestCase):
    def test_complete_payload(self):
        names = {p.parent.name for p in (ROOT / 'skills').glob('*/SKILL.md')}
        self.assertGreaterEqual(len(names), 59)
        self.assertEqual(names, {p.parent.name for p in (ROOT / 'skills').glob('*/evals.md')})
        self.assertGreaterEqual(len(list((ROOT / 'rules').rglob('*.md'))), 22)
        self.assertGreaterEqual(len(list((ROOT / 'agents').glob('*.md'))), 15)
        for group in ('agents', 'rules', 'skills'):
            for f in (ROOT / group).rglob('*.md'):
                self.assertTrue(f.read_text(encoding="utf-8").strip(), str(f))
