"""Aggregate allowlisted counters locally. Never upload or echo an input record."""
import json
from pathlib import Path
import runpy
import sys

ROOT = Path(__file__).resolve().parents[1]
schema = runpy.run_path(str(ROOT / "tools/trace-check.py"))


def summarize(folder):
    counts = dict.fromkeys(sorted(schema["GATES"]), 0)
    unknown = records = 0
    for path in folder.glob("*.jsonl"):
        if path.resolve(strict=True) != path or schema["check_file"](path):
            raise ValueError("untrusted trace")
        with path.open(encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    row = json.loads(line)
                    counts[row["gate"]] += 1
                    records += 1
                    unknown += row.get("usage_known") is not True
    return dict(schema=1, records=records, gates=counts, usage_unknown=unknown)


if __name__ == "__main__":
    try:
        print(json.dumps(summarize(ROOT / "state/traces")))
    except (OSError, KeyError, TypeError, ValueError):
        sys.exit("Invalid local traces. Run verify locally.")
