import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import transcript_queue


class TranscriptQueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.base = self.root / "inbox" / "transcribers" / "md"
        self.base.mkdir(parents=True)
        self.output = self.root / "state" / "claims.jsonl"

    def write_transcript(self, text):
        path = self.base / "harness" / "sample.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_build_is_timestamped_idempotent_and_review_only(self):
        self.write_transcript("[00:01] First claim\ncontinued detail\n\n[00:02] Second claim\n")
        first = transcript_queue.build_queue(self.root, self.output)
        self.assertEqual(first["claims"], 2)
        self.assertEqual(first["new"], 2)
        rows = transcript_queue.read_queue(self.output)
        self.assertEqual([row["timecode"] for row in rows], ["00:01", "00:02"])
        self.assertEqual(rows[0]["line"], 1)
        self.assertIn("continued detail", rows[0]["text"])
        self.assertTrue(all(row["status"] == "needs_review" for row in rows))
        self.assertTrue(all("command" not in row and "contract" not in row for row in rows))
        original = self.output.read_bytes()
        second = transcript_queue.build_queue(self.root, self.output)
        self.assertEqual(second["new"], 0)
        self.assertEqual(self.output.read_bytes(), original)
        self.assertEqual(transcript_queue.next_claim(self.output)["id"], rows[0]["id"])

    def test_build_preserves_reviewed_status(self):
        self.write_transcript("[00:01] First claim\n[00:02] Second claim\n")
        transcript_queue.build_queue(self.root, self.output)
        rows = transcript_queue.read_queue(self.output)
        rows[0]["status"] = "done"
        self.output.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        transcript_queue.build_queue(self.root, self.output)
        self.assertEqual(transcript_queue.read_queue(self.output)[0]["status"], "done")
        self.assertEqual(transcript_queue.next_claim(self.output)["timecode"], "00:02")

    def test_hours_and_empty_transcript(self):
        self.write_transcript("[02:29:49] Bounded loop\n")
        transcript_queue.build_queue(self.root, self.output)
        self.assertEqual(transcript_queue.read_queue(self.output)[0]["timecode"], "02:29:49")
        self.write_transcript("no timestamp here\n")
        other = self.root / "other.jsonl"
        result = transcript_queue.build_queue(self.root, other)
        self.assertEqual(result["claims"], 0)

    def test_backticked_timecodes_from_real_transcripts(self):
        self.write_transcript("`[00:10] First claim\ncontinued\n\n`[01:02:03] Hours claim\n")
        result = transcript_queue.build_queue(self.root, self.output)
        self.assertEqual(result["claims"], 2)
        rows = transcript_queue.read_queue(self.output)
        self.assertEqual([row["timecode"] for row in rows], ["00:10", "01:02:03"])
        self.assertEqual(rows[0]["line"], 1)
        self.assertIn("continued", rows[0]["text"])
        self.assertEqual(rows[1]["line"], 4)

    def test_source_outside_root_is_rejected(self):
        self.write_transcript("[00:01] claim\n")
        with self.assertRaises(ValueError):
            transcript_queue.build_queue(self.root, self.output, ["../outside.md"])

    def make_contract(self, claim, passing=True, index=0):
        tests = self.root / "tests"
        tests.mkdir(exist_ok=True)
        test = tests / "test_bounded.py"
        test.write_text("import unittest\nclass Bounded(unittest.TestCase):\n    def test_bounded(self):\n"
                        + ("        self.assertTrue(True)\n" if passing else "        self.fail('no')\n"),
                        encoding="utf-8")
        relative = "tests/test_bounded.py"
        contract = {
            "id": "bounded-task", "claim_id": claim["id"], "title": "Bounded",
            "goal": "Run the pinned test", "acceptance": "Pinned test passes", "free_only": True,
            "files": [relative], "tests": [relative],
            "test_sha256": {relative: hashlib.sha256(test.read_bytes()).hexdigest()},
            "budget": {"seconds": 30, "tokens": 1000, "usd": 0},
        }
        (self.root / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
        rows = transcript_queue.read_queue(self.output)
        rows[index]["contract"] = "contract.json"
        self.output.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    def test_bounded_run_done_only_after_green_gate(self):
        self.write_transcript("[00:01] claim\n")
        transcript_queue.build_queue(self.root, self.output)
        claim = transcript_queue.next_claim(self.output)
        self.make_contract(claim)
        result = transcript_queue.run_bounded(self.root, self.output, rounds=1, seconds=30)
        self.assertEqual(result["gate"], "ok")
        self.assertEqual(transcript_queue.read_queue(self.output)[0]["status"], "done")
        self.assertTrue((self.root / "state" / "tasks" / "perpetual" / "task-gate.jsonl").exists())

    def test_bounded_run_blocks_failed_gate(self):
        self.write_transcript("[00:01] claim\n")
        transcript_queue.build_queue(self.root, self.output)
        claim = transcript_queue.next_claim(self.output)
        self.make_contract(claim, passing=False)
        result = transcript_queue.run_bounded(self.root, self.output, rounds=1, seconds=30)
        self.assertEqual(result["gate"], "blocked")
        self.assertEqual(transcript_queue.read_queue(self.output)[0]["status"], "blocked")

    def test_bounded_run_stops_without_contract(self):
        self.write_transcript("[00:01] claim\n")
        transcript_queue.build_queue(self.root, self.output)
        result = transcript_queue.run_bounded(self.root, self.output, rounds=3, seconds=30)
        self.assertEqual(result["records"][0]["reason"], "no_contract")
        self.assertEqual(transcript_queue.read_queue(self.output)[0]["status"], "needs_review")

    def test_require_contract_selects_contracted_claim(self):
        self.write_transcript("[00:01] first\n[00:02] second\n")
        transcript_queue.build_queue(self.root, self.output)
        rows = transcript_queue.read_queue(self.output)
        self.assertIsNone(transcript_queue.next_claim(self.output, require_contract=True))
        self.make_contract(rows[1], index=1)
        selected = transcript_queue.next_claim(self.output, require_contract=True)
        self.assertEqual(selected["id"], rows[1]["id"])

    def test_bounded_run_allows_min_seconds_and_rejects_leading_slash(self):
        self.write_transcript("[00:01] claim\n")
        transcript_queue.build_queue(self.root, self.output)
        claim = transcript_queue.next_claim(self.output)
        self.make_contract(claim)
        result = transcript_queue.run_bounded(self.root, self.output, rounds=1, seconds=10)
        self.assertEqual(result["gate"], "ok")
        self.output.write_text(json.dumps({
            "id": claim["id"], "source": "x", "line": 1, "timecode": "00:01", "text": "x",
            "status": "needs_review", "contract": "/outside.json"}) + "\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            transcript_queue.run_bounded(self.root, self.output, rounds=1, seconds=10)

    def test_claim_id_uses_stored_truncated_text(self):
        prefix = "x" * 500
        self.write_transcript(f"`[00:01] {prefix} old tail\n")
        transcript_queue.build_queue(self.root, self.output)
        first = transcript_queue.read_queue(self.output)[0]
        self.write_transcript(f"`[00:01] {prefix} new tail\n")
        result = transcript_queue.build_queue(self.root, self.output)
        rows = transcript_queue.read_queue(self.output)
        self.assertEqual(result["new"], 0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], first["id"])
        self.assertEqual(len(rows[0]["text"]), 500)

    def test_bounded_run_rejects_contract_for_other_claim(self):
        self.write_transcript("[00:01] claim\n")
        transcript_queue.build_queue(self.root, self.output)
        claim = transcript_queue.next_claim(self.output)
        self.make_contract(claim)
        contract = json.loads((self.root / "contract.json").read_text(encoding="utf-8"))
        contract["claim_id"] = "other-claim"
        (self.root / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
        with self.assertRaises(ValueError):
            transcript_queue.run_bounded(self.root, self.output, rounds=1, seconds=30)
        self.assertEqual(transcript_queue.read_queue(self.output)[0]["status"], "needs_review")

    def test_bounded_run_rejects_contract_outside_root(self):
        self.write_transcript("[00:01] claim\n")
        transcript_queue.build_queue(self.root, self.output)
        for contract_path in ("../outside.json", str(self.root / "outside.json")):
            rows = transcript_queue.read_queue(self.output)
            rows[0]["contract"] = contract_path
            self.output.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            with self.assertRaises(ValueError):
                transcript_queue.run_bounded(self.root, self.output, rounds=1, seconds=30)


if __name__ == "__main__":
    unittest.main()
