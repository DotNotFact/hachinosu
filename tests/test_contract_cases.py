import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ContractSuite(unittest.TestCase):
    def test_exact_contracts(self):
        rows = json.loads((ROOT / "evals/contracts.json").read_text(encoding="utf-8"))
        self.assertEqual(len(rows), 16)
        self.assertEqual({r["id"] for r in rows}, {f"{g}{n:02}" for g in "EG" for n in range(1,9)})
        self.assertEqual(len({r["prompt"] for r in rows}), 16)
        for row in rows:
            guide = ROOT / row["guide"]
            self.assertEqual(guide.resolve().parent, ROOT / ("agents" if row["id"][0]=="E" else "rules"))
            self.assertTrue(guide.is_file(), row["guide"])
            for field in ("prompt", "expected", "fail"):
                self.assertTrue(row[field].strip())
            self.assertNotEqual(row["expected"], row["fail"])
