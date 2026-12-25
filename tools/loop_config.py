#!/usr/bin/env python3
"""Loop Engineering config for perpetual loops (T11 / #85).

File: state/tasks/<task>/loop.json (default for perpetual:
state/tasks/perpetual/loop.json).

Schema (all sections and keys are optional; missing file -> defaults):
{
  "schema": 1,
  "autonomy_level": "review-only" | "bounded" | "autonomous",
  "discovery": {
    "sources": ["claims", "counts", "backlog", "transcripts", "queue", "reviewer"],
    "commands": [],        # list of argv lists, local-only, never executed by perpetual
    "network": false      # true is rejected: discovery is offline
  },
  "isolation": {
    "worktree": false,
    "dir": ".worktrees"
  },
  "verification": {
    "required": true,
    "tiers": [0],          # subset of [0, 1, 2]
    "commands": []        # list of argv lists
  },
  "persistence": {
    "rounds": "state/tasks/perpetual/perpetual-rounds.jsonl",
    "journal": "state/tasks/perpetual/loop"
  },
  "stop_rules": {
    "max_rounds": null,        # null or integer 1..100
    "max_empty_rounds": null,  # null or integer >= 0 (0 = disabled)
    "max_wall_seconds": null,  # null or number > 0
    "max_tokens": null         # null or integer >= 0 (0 = zero budget)
  }
}

Autonomy levels (closed enum):
  review-only  (default) - loop observes and records, findings wait for human
                 review; no autonomous repair or commits.
  bounded      - loop may run only inside stop_rules and stops on the first
                 limit.
  autonomous   - loop may run full cycles unattended inside stop_rules; still
                 local/free-only and still stops on any limit. Every level
                 stops on loop_control BLOCKED/REJECTED/ERROR.

Validation: unknown keys or wrong types raise ValueError with the full key path.
A missing file is not an error and yields DEFAULT_CONFIG.

CLI:
  python tools\\loop_config.py show [PATH] [--json]
  python tools\\loop_config.py validate [PATH] [--json]
Exit: 0 valid/shown, 2 invalid config or input error.
"""
import argparse
import copy
import json
import math
import sys
from pathlib import Path

SCHEMA_VERSION = 1
CONFIG_NAME = "loop.json"
DEFAULT_RELATIVE_PATH = "state/tasks/perpetual/loop.json"
AUTONOMY_LEVELS = ("review-only", "bounded", "autonomous")
AUTONOMY_DESCRIPTIONS = {
    "review-only": "loop observes and records; findings wait for human review",
    "bounded": "loop acts only inside stop_rules and stops on the first limit",
    "autonomous": "loop runs full cycles unattended inside stop_rules (local/free only)",
}
DEFAULT_DISCOVERY_SOURCES = (
    "claims", "counts", "backlog", "transcripts", "queue", "reviewer",
)
KNOWN_TIERS = (0, 1, 2)
EXIT_OK = 0
EXIT_ERROR = 2

DEFAULT_CONFIG = {
    "schema": SCHEMA_VERSION,
    "autonomy_level": "review-only",
    "discovery": {
        "sources": list(DEFAULT_DISCOVERY_SOURCES),
        "commands": [],
        "network": False,
    },
    "isolation": {
        "worktree": False,
        "dir": ".worktrees",
    },
    "verification": {
        "required": True,
        "tiers": [0],
        "commands": [],
    },
    "persistence": {
        "rounds": "state/tasks/perpetual/perpetual-rounds.jsonl",
        "journal": "state/tasks/perpetual/loop",
    },
    "stop_rules": {
        "max_rounds": None,
        "max_empty_rounds": None,
        "max_wall_seconds": None,
        "max_tokens": None,
    },
}


def default_config():
    """Return a deep copy of DEFAULT_CONFIG."""
    return copy.deepcopy(DEFAULT_CONFIG)


def _check_unknown(mapping, where, allowed):
    unknown = sorted(key for key in mapping if key not in allowed)
    if unknown:
        raise ValueError(
            f"{where}: unknown key(s) {', '.join(repr(key) for key in unknown)}; "
            f"allowed: {', '.join(sorted(allowed))}")


def _expect_bool(value, where):
    if not isinstance(value, bool):
        raise ValueError(f"{where} must be a boolean, got {type(value).__name__}")
    return value


def _expect_int(value, where, minimum=None, maximum=None):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{where} must be an integer, got {type(value).__name__}")
    if minimum is not None and value < minimum:
        raise ValueError(f"{where} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{where} must be <= {maximum}, got {value}")
    return value


def _expect_positive_number(value, where):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{where} must be a number, got {type(value).__name__}")
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{where} must be a finite number > 0, got {value!r}")
    return value


def _expect_path(value, where):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{where} must be a non-empty path string")
    if len(value) > 500:
        raise ValueError(f"{where} is too long (max 500 characters)")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError(f"{where} contains control characters")
    return value


def _expect_str_list(value, where):
    if not isinstance(value, list):
        raise ValueError(f"{where} must be a list of strings")
    result = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{where}[{index}] must be a non-empty string")
        if len(item) > 100:
            raise ValueError(f"{where}[{index}] is too long (max 100 characters)")
        if any(ord(char) < 32 or ord(char) == 127 for char in item):
            raise ValueError(f"{where}[{index}] contains control characters")
        if item in result:
            raise ValueError(f"{where} contains duplicate value {item!r}")
        result.append(item)
    return result


def _expect_commands(value, where):
    if not isinstance(value, list):
        raise ValueError(f"{where} must be a list of argv lists")
    result = []
    for index, item in enumerate(value):
        if not isinstance(item, list) or not item:
            raise ValueError(
                f"{where}[{index}] must be a non-empty list of arguments")
        if not all(isinstance(arg, str) and arg for arg in item):
            raise ValueError(
                f"{where}[{index}] must contain non-empty strings only")
        result.append(list(item))
    return result


def validate_config(data):
    """Validate a loop config object and fill defaults.

    Raises ValueError with a readable message for unknown keys and wrong types.
    Returns a normalized deep copy; ``data`` is not mutated.
    """
    if not isinstance(data, dict):
        raise ValueError("loop config must be a JSON object")
    _check_unknown(data, "loop config", set(DEFAULT_CONFIG))

    schema = data.get("schema", SCHEMA_VERSION)
    if isinstance(schema, bool) or not isinstance(schema, int) or schema != SCHEMA_VERSION:
        raise ValueError(
            f"loop config: schema must be the integer {SCHEMA_VERSION}, got {schema!r}")

    autonomy = data.get("autonomy_level", DEFAULT_CONFIG["autonomy_level"])
    if not isinstance(autonomy, str) or autonomy not in AUTONOMY_LEVELS:
        raise ValueError(
            f"autonomy_level must be one of {list(AUTONOMY_LEVELS)}, got {autonomy!r}")

    raw_discovery = data.get("discovery", {})
    if not isinstance(raw_discovery, dict):
        raise ValueError("discovery must be a JSON object")
    _check_unknown(raw_discovery, "discovery", set(DEFAULT_CONFIG["discovery"]))
    discovery_defaults = DEFAULT_CONFIG["discovery"]
    sources = raw_discovery.get("sources", list(discovery_defaults["sources"]))
    sources = _expect_str_list(sources, "discovery.sources")
    if not sources:
        raise ValueError("discovery.sources must contain at least one source")
    commands = raw_discovery.get("commands", [])
    commands = _expect_commands(commands, "discovery.commands")
    network = raw_discovery.get("network", discovery_defaults["network"])
    network = _expect_bool(network, "discovery.network")
    if network:
        raise ValueError("discovery.network must be false: discovery is offline")

    raw_isolation = data.get("isolation", {})
    if not isinstance(raw_isolation, dict):
        raise ValueError("isolation must be a JSON object")
    _check_unknown(raw_isolation, "isolation", set(DEFAULT_CONFIG["isolation"]))
    isolation_defaults = DEFAULT_CONFIG["isolation"]
    worktree = raw_isolation.get("worktree", isolation_defaults["worktree"])
    worktree = _expect_bool(worktree, "isolation.worktree")
    worktree_dir = raw_isolation.get("dir", isolation_defaults["dir"])
    worktree_dir = _expect_path(worktree_dir, "isolation.dir")

    raw_verification = data.get("verification", {})
    if not isinstance(raw_verification, dict):
        raise ValueError("verification must be a JSON object")
    _check_unknown(raw_verification, "verification", set(DEFAULT_CONFIG["verification"]))
    verification_defaults = DEFAULT_CONFIG["verification"]
    required = raw_verification.get("required", verification_defaults["required"])
    required = _expect_bool(required, "verification.required")
    tiers = raw_verification.get("tiers", list(verification_defaults["tiers"]))
    if not isinstance(tiers, list) or not tiers:
        raise ValueError("verification.tiers must be a non-empty list of tiers")
    checked_tiers = []
    for index, tier in enumerate(tiers):
        if isinstance(tier, bool) or not isinstance(tier, int):
            raise ValueError(f"verification.tiers[{index}] must be an integer")
        if tier not in KNOWN_TIERS:
            raise ValueError(
                f"verification.tiers[{index}] must be one of {list(KNOWN_TIERS)}, got {tier!r}")
        if tier in checked_tiers:
            raise ValueError(f"verification.tiers contains duplicate tier {tier}")
        checked_tiers.append(tier)
    verification_commands = raw_verification.get("commands", [])
    verification_commands = _expect_commands(verification_commands, "verification.commands")

    raw_persistence = data.get("persistence", {})
    if not isinstance(raw_persistence, dict):
        raise ValueError("persistence must be a JSON object")
    _check_unknown(raw_persistence, "persistence", set(DEFAULT_CONFIG["persistence"]))
    persistence_defaults = DEFAULT_CONFIG["persistence"]
    rounds_path = raw_persistence.get("rounds", persistence_defaults["rounds"])
    rounds_path = _expect_path(rounds_path, "persistence.rounds")
    journal_path = raw_persistence.get("journal", persistence_defaults["journal"])
    journal_path = _expect_path(journal_path, "persistence.journal")

    raw_stop = data.get("stop_rules", {})
    if not isinstance(raw_stop, dict):
        raise ValueError("stop_rules must be a JSON object")
    _check_unknown(raw_stop, "stop_rules", set(DEFAULT_CONFIG["stop_rules"]))
    stop_defaults = DEFAULT_CONFIG["stop_rules"]
    max_rounds = raw_stop.get("max_rounds", stop_defaults["max_rounds"])
    if max_rounds is not None:
        max_rounds = _expect_int(max_rounds, "stop_rules.max_rounds", 1, 100)
    max_empty = raw_stop.get("max_empty_rounds", stop_defaults["max_empty_rounds"])
    if max_empty is not None:
        max_empty = _expect_int(max_empty, "stop_rules.max_empty_rounds", 0, 1000)
    max_wall = raw_stop.get("max_wall_seconds", stop_defaults["max_wall_seconds"])
    if max_wall is not None:
        max_wall = _expect_positive_number(max_wall, "stop_rules.max_wall_seconds")
    max_tokens = raw_stop.get("max_tokens", stop_defaults["max_tokens"])
    if max_tokens is not None:
        max_tokens = _expect_int(max_tokens, "stop_rules.max_tokens", 0, 10 ** 12)

    return {
        "schema": SCHEMA_VERSION,
        "autonomy_level": autonomy,
        "discovery": {
            "sources": list(sources),
            "commands": [list(cmd) for cmd in commands],
            "network": network,
        },
        "isolation": {
            "worktree": worktree,
            "dir": worktree_dir,
        },
        "verification": {
            "required": required,
            "tiers": list(checked_tiers),
            "commands": [list(cmd) for cmd in verification_commands],
        },
        "persistence": {
            "rounds": rounds_path,
            "journal": journal_path,
        },
        "stop_rules": {
            "max_rounds": max_rounds,
            "max_empty_rounds": max_empty,
            "max_wall_seconds": max_wall,
            "max_tokens": max_tokens,
        },
    }


def default_path(root=None):
    """Default loop.json path (state/tasks/perpetual/loop.json)."""
    base = Path(root) if root is not None else Path(__file__).resolve().parents[1]
    return base / DEFAULT_RELATIVE_PATH


def load_config(path=None):
    """Load and validate loop.json; a missing file yields defaults."""
    target = default_path() if path is None else Path(path)
    if not target.exists():
        return default_config()
    if not target.is_file():
        raise ValueError(f"loop config is not a file: {target}")
    try:
        text = target.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"cannot read loop config {target}: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in loop config {target}: {exc}") from exc
    try:
        return validate_config(data)
    except ValueError as exc:
        raise ValueError(f"{target}: {exc}") from exc


def _format_human(config):
    lines = [
        f"schema: {config['schema']}",
        f"autonomy_level: {config['autonomy_level']} "
        f"({AUTONOMY_DESCRIPTIONS[config['autonomy_level']]})",
        f"discovery.sources: {', '.join(config['discovery']['sources'])}",
        f"discovery.commands: {len(config['discovery']['commands'])}",
        f"discovery.network: {config['discovery']['network']}",
        f"isolation.worktree: {config['isolation']['worktree']}",
        f"isolation.dir: {config['isolation']['dir']}",
        f"verification.required: {config['verification']['required']}",
        f"verification.tiers: {config['verification']['tiers']}",
        f"verification.commands: {len(config['verification']['commands'])}",
        f"persistence.rounds: {config['persistence']['rounds']}",
        f"persistence.journal: {config['persistence']['journal']}",
    ]
    for key, value in config["stop_rules"].items():
        lines.append(f"stop_rules.{key}: {value}")
    return "\n".join(lines)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="loop_config.py", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("show", "print the resolved config"),
        ("validate", "validate loop.json and print ok"),
    ):
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument("path", nargs="?", default=None,
                          help=f"path to loop.json (default: {DEFAULT_RELATIVE_PATH})")
        cmd.add_argument("--json", action="store_true",
                          help="print machine-readable JSON")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    target = default_path() if args.path is None else Path(args.path)
    try:
        config = load_config(args.path)
    except ValueError as exc:
        if args.json:
            print(json.dumps(
                {"ok": False, "valid": False, "path": str(target),
                 "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"loop-config failed: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if args.command == "show":
        if args.json:
            print(json.dumps(config, ensure_ascii=False))
        else:
            print(_format_human(config))
        return EXIT_OK
    result = {
        "ok": True,
        "valid": True,
        "path": str(target),
        "exists": target.is_file(),
        "autonomy_level": config["autonomy_level"],
        "config": config,
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"valid: {target} "
              f"(exists={result['exists']}, autonomy_level={config['autonomy_level']})")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
