"""Harness profiles by model class with non-negotiable hard guarantees.

minimal  - frontier models: fewer hints, acceptance-only review.
guided   - local/SLM models: short steps, one question at a time, more deterministic gates.

CLI: python tools\\harness_profile.py show <minimal|guided> [--json]
     python tools\\harness_profile.py list
"""
import argparse
import json
import sys

HARD_GUARANTEES = {
    "approvals": True,
    "no_secret_reads": True,
    "verify_required": True,
    "sandbox_required": True,
}
PROFILES = {
    "minimal": {
        "name": "minimal",
        "for": "frontier",
        "prompt_style": "minimal",
        "reviewers": "acceptance-only",
        "max_rounds": 10,
        "tool_loading": "on-demand",
        "hard_guarantees": dict(HARD_GUARANTEES),
    },
    "guided": {
        "name": "guided",
        "for": "slm-local",
        "prompt_style": "short-steps-one-question-at-a-time",
        "reviewers": "step-acceptance",
        "max_rounds": 5,
        "tool_loading": "explicit",
        "hard_guarantees": dict(HARD_GUARANTEES),
    },
}


def validate(profile):
    if not isinstance(profile, dict):
        raise ValueError("profile must be an object")
    name = profile.get("name")
    if name not in PROFILES:
        raise ValueError("unknown profile")
    guarantees = profile.get("hard_guarantees")
    if not isinstance(guarantees, dict) or any(guarantees.get(key) is not True
                                                 for key in HARD_GUARANTEES):
        raise ValueError("hard guarantees must all be true")
    return profile


def show(name):
    if name not in PROFILES:
        raise ValueError("unknown profile")
    return validate(PROFILES[name])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    show_cmd = sub.add_parser("show")
    show_cmd.add_argument("name")
    show_cmd.add_argument("--json", action="store_true")
    sub.add_parser("list")
    args = parser.parse_args(argv)
    try:
        if args.command == "list":
            result = sorted(PROFILES)
        else:
            result = show(args.name)
    except (TypeError, ValueError) as exc:
        print(f"harness-profile failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
