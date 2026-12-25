import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "loop_config.py"
sys.path.insert(0, str(ROOT / "tools"))
import loop_config


class LoopConfigLoadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def write(self, data, name="loop.json"):
        path = self.dir / name
        if isinstance(data, str):
            path.write_text(data, encoding="utf-8")
        else:
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def test_default_path_is_perpetual_loop_json(self):
        expected = (
            ROOT / "state" / "tasks" / "perpetual" / "loop.json")
        self.assertEqual(loop_config.default_path(), expected)
        self.assertEqual(loop_config.default_path(self.dir),
                         self.dir / "state" / "tasks" / "perpetual" / "loop.json")

    def test_default_config_is_closed_schema_with_autonomy_enum(self):
        config = loop_config.default_config()
        self.assertEqual(config, loop_config.DEFAULT_CONFIG)
        self.assertEqual(config["schema"], 1)
        self.assertEqual(config["autonomy_level"], "review-only")
        self.assertEqual(
            loop_config.AUTONOMY_LEVELS,
            ("review-only", "bounded", "autonomous"))
        self.assertEqual(set(config["stop_rules"]), {
            "max_rounds", "max_empty_rounds", "max_wall_seconds",
            "max_tokens"})
        self.assertEqual(config["discovery"]["commands"], [])
        self.assertFalse(config["discovery"]["network"])
        self.assertFalse(config["isolation"]["worktree"])
        self.assertTrue(config["verification"]["required"])

    def test_default_config_returns_independent_copy(self):
        first = loop_config.default_config()
        second = loop_config.default_config()
        first["discovery"]["sources"].append("mutated")
        first["stop_rules"]["max_rounds"] = 99
        self.assertNotIn("mutated", second["discovery"]["sources"])
        self.assertIsNone(second["stop_rules"]["max_rounds"])
        self.assertEqual(second, loop_config.DEFAULT_CONFIG)

    def test_missing_file_returns_defaults(self):
        self.assertEqual(
            loop_config.load_config(self.dir / "missing.json"),
            loop_config.default_config())

    def test_missing_file_in_missing_directory_returns_defaults(self):
        self.assertEqual(
            loop_config.load_config(self.dir / "no" / "such" / "loop.json"),
            loop_config.default_config())

    def test_empty_object_returns_defaults(self):
        path = self.write({})
        self.assertEqual(loop_config.load_config(path),
                         loop_config.default_config())

    def test_valid_minimal_config_fills_defaults(self):
        path = self.write({
            "autonomy_level": "bounded",
            "stop_rules": {"max_rounds": 2},
        })
        config = loop_config.load_config(path)
        self.assertEqual(config["autonomy_level"], "bounded")
        self.assertEqual(config["stop_rules"]["max_rounds"], 2)
        self.assertIsNone(config["stop_rules"]["max_empty_rounds"])
        self.assertIsNone(config["stop_rules"]["max_wall_seconds"])
        self.assertIsNone(config["stop_rules"]["max_tokens"])
        self.assertEqual(config["discovery"]["sources"],
                         list(loop_config.DEFAULT_DISCOVERY_SOURCES))
        self.assertEqual(config["persistence"]["journal"],
                         "state/tasks/perpetual/loop")

    def test_valid_full_config(self):
        raw = {
            "schema": 1,
            "autonomy_level": "autonomous",
            "discovery": {
                "sources": ["claims", "counts"],
                "commands": [["python", "-m", "unittest"]],
                "network": False,
            },
            "isolation": {"worktree": True, "dir": ".worktrees"},
            "verification": {
                "required": False,
                "tiers": [0, 1, 2],
                "commands": [["python", "-m", "unittest", "tests.test_perpetual"]],
            },
            "persistence": {
                "rounds": "state/tasks/demo/rounds.jsonl",
                "journal": "state/tasks/demo/loop",
            },
            "stop_rules": {
                "max_rounds": 10,
                "max_empty_rounds": 3,
                "max_wall_seconds": 90.5,
                "max_tokens": 120000,
            },
        }
        config = loop_config.validate_config(raw)
        self.assertEqual(config, raw)
        self.assertEqual(loop_config.load_config(self.write(raw)), raw)
        self.assertEqual(raw["discovery"]["sources"], ["claims", "counts"])

    def test_all_autonomy_levels_are_accepted(self):
        for level in ("review-only", "bounded", "autonomous"):
            with self.subTest(level=level):
                config = loop_config.validate_config({"autonomy_level": level})
                self.assertEqual(config["autonomy_level"], level)

    def test_zero_empty_rounds_and_zero_tokens_are_valid_boundaries(self):
        config = loop_config.validate_config({
            "stop_rules": {"max_empty_rounds": 0, "max_tokens": 0},
        })
        self.assertEqual(config["stop_rules"]["max_empty_rounds"], 0)
        self.assertEqual(config["stop_rules"]["max_tokens"], 0)

    def test_unknown_keys_raise_value_error_with_key_name(self):
        cases = [
            ({"bogus": 1}, "loop config"),
            ({"discovery": {"bogus": 1}}, "discovery"),
            ({"isolation": {"bogus": 1}}, "isolation"),
            ({"verification": {"bogus": 1}}, "verification"),
            ({"persistence": {"bogus": 1}}, "persistence"),
            ({"stop_rules": {"bogus": 1}}, "stop_rules"),
        ]
        for raw, where in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError) as ctx:
                    loop_config.validate_config(raw)
                message = str(ctx.exception)
                self.assertIn("unknown key", message)
                self.assertIn("bogus", message)
                self.assertIn(where, message)

    def test_invalid_autonomy_level_raises(self):
        for value in ("manual", "AUTONOMOUS", "", 1, None, True):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    loop_config.validate_config({"autonomy_level": value})
                self.assertIn("autonomy_level", str(ctx.exception))
                self.assertIn("review-only", str(ctx.exception))

    def test_wrong_root_or_section_types_raise(self):
        cases = [
            ([], "loop config must be a JSON object"),
            ("{}", "loop config must be a JSON object"),
            ({"discovery": []}, "discovery must be a JSON object"),
            ({"isolation": "x"}, "isolation must be a JSON object"),
            ({"verification": 1}, "verification must be a JSON object"),
            ({"persistence": []}, "persistence must be a JSON object"),
            ({"stop_rules": 1}, "stop_rules must be a JSON object"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError) as ctx:
                    loop_config.validate_config(raw)
                self.assertIn(expected, str(ctx.exception))

    def test_schema_must_be_integer_one(self):
        for value in (0, 2, "1", True, 1.0, None):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    loop_config.validate_config({"schema": value})
                self.assertIn("schema", str(ctx.exception))

    def test_discovery_validation(self):
        cases = [
            ({"discovery": {"sources": "claims"}}, "discovery.sources"),
            ({"discovery": {"sources": []}}, "discovery.sources"),
            ({"discovery": {"sources": [""]}}, "discovery.sources[0]"),
            ({"discovery": {"sources": ["claims", "claims"]}}, "duplicate"),
            ({"discovery": {"sources": [1]}}, "discovery.sources[0]"),
            ({"discovery": {"commands": "echo hi"}}, "discovery.commands"),
            ({"discovery": {"commands": [[]]}}, "discovery.commands[0]"),
            ({"discovery": {"commands": [[""]]}}, "discovery.commands[0]"),
            ({"discovery": {"commands": [[1]]}}, "discovery.commands[0]"),
            ({"discovery": {"network": "false"}}, "discovery.network"),
        ]
        for raw, needle in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError) as ctx:
                    loop_config.validate_config(raw)
                self.assertIn(needle, str(ctx.exception))

    def test_discovery_network_true_is_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            loop_config.validate_config({"discovery": {"network": True}})
        self.assertIn("discovery.network", str(ctx.exception))
        self.assertIn("offline", str(ctx.exception))

    def test_isolation_validation(self):
        cases = [
            ({"isolation": {"worktree": "true"}}, "isolation.worktree"),
            ({"isolation": {"worktree": 1}}, "isolation.worktree"),
            ({"isolation": {"dir": ""}}, "isolation.dir"),
            ({"isolation": {"dir": 5}}, "isolation.dir"),
            ({"isolation": {"dir": "bad\npath"}}, "isolation.dir"),
        ]
        for raw, needle in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError) as ctx:
                    loop_config.validate_config(raw)
                self.assertIn(needle, str(ctx.exception))

    def test_verification_validation(self):
        cases = [
            ({"verification": {"required": "yes"}}, "verification.required"),
            ({"verification": {"tiers": 0}}, "verification.tiers"),
            ({"verification": {"tiers": []}}, "verification.tiers"),
            ({"verification": {"tiers": [3]}}, "verification.tiers[0]"),
            ({"verification": {"tiers": [True]}}, "verification.tiers[0]"),
            ({"verification": {"tiers": [0, 0]}}, "duplicate tier"),
            ({"verification": {"commands": [[]]}}, "verification.commands[0]"),
        ]
        for raw, needle in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError) as ctx:
                    loop_config.validate_config(raw)
                self.assertIn(needle, str(ctx.exception))

    def test_persistence_validation(self):
        cases = [
            ({"persistence": {"rounds": 1}}, "persistence.rounds"),
            ({"persistence": {"rounds": ""}}, "persistence.rounds"),
            ({"persistence": {"journal": None}}, "persistence.journal"),
            ({"persistence": {"journal": "bad\x00path"}}, "persistence.journal"),
        ]
        for raw, needle in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError) as ctx:
                    loop_config.validate_config(raw)
                self.assertIn(needle, str(ctx.exception))

    def test_stop_rules_wrong_types_and_negative_values_raise(self):
        cases = [
            ({"stop_rules": {"max_rounds": "2"}}, "stop_rules.max_rounds"),
            ({"stop_rules": {"max_rounds": True}}, "stop_rules.max_rounds"),
            ({"stop_rules": {"max_rounds": 0}}, "stop_rules.max_rounds"),
            ({"stop_rules": {"max_rounds": -1}}, "stop_rules.max_rounds"),
            ({"stop_rules": {"max_rounds": 101}}, "stop_rules.max_rounds"),
            ({"stop_rules": {"max_rounds": 2.5}}, "stop_rules.max_rounds"),
            ({"stop_rules": {"max_empty_rounds": -1}}, "stop_rules.max_empty_rounds"),
            ({"stop_rules": {"max_empty_rounds": "1"}}, "stop_rules.max_empty_rounds"),
            ({"stop_rules": {"max_empty_rounds": True}}, "stop_rules.max_empty_rounds"),
            ({"stop_rules": {"max_wall_seconds": 0}}, "stop_rules.max_wall_seconds"),
            ({"stop_rules": {"max_wall_seconds": -5}}, "stop_rules.max_wall_seconds"),
            ({"stop_rules": {"max_wall_seconds": True}}, "stop_rules.max_wall_seconds"),
            ({"stop_rules": {"max_wall_seconds": "5"}}, "stop_rules.max_wall_seconds"),
            ({"stop_rules": {"max_tokens": -1}}, "stop_rules.max_tokens"),
            ({"stop_rules": {"max_tokens": 1.5}}, "stop_rules.max_tokens"),
            ({"stop_rules": {"max_tokens": True}}, "stop_rules.max_tokens"),
            ({"stop_rules": {"max_tokens": "10"}}, "stop_rules.max_tokens"),
        ]
        for raw, needle in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError) as ctx:
                    loop_config.validate_config(raw)
                self.assertIn(needle, str(ctx.exception))

    def test_invalid_json_file_raises_value_error_with_path(self):
        path = self.write("{broken")
        with self.assertRaises(ValueError) as ctx:
            loop_config.load_config(path)
        self.assertIn(str(path), str(ctx.exception))
        self.assertIn("JSON", str(ctx.exception))

    def test_directory_path_is_not_a_file(self):
        with self.assertRaises(ValueError) as ctx:
            loop_config.load_config(self.dir)
        self.assertIn("not a file", str(ctx.exception))

    def test_file_with_unknown_key_reports_path_and_key(self):
        path = self.write({"stop_rules": {"max_rounds": 2, "typo": 1}})
        with self.assertRaises(ValueError) as ctx:
            loop_config.load_config(path)
        message = str(ctx.exception)
        self.assertIn(str(path), message)
        self.assertIn("typo", message)

    def test_load_config_uses_default_path_when_called_without_path(self):
        default = loop_config.DEFAULT_CONFIG["persistence"]["rounds"]
        self.assertTrue(default.endswith("perpetual-rounds.jsonl"))
        path = self.dir / "state" / "tasks" / "perpetual" / "loop.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"autonomy_level": "bounded"}), encoding="utf-8")
        original = loop_config.default_path
        try:
            loop_config.default_path = lambda root=None: path
            config = loop_config.load_config()
        finally:
            loop_config.default_path = original
        self.assertEqual(config["autonomy_level"], "bounded")


class LoopConfigCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def write(self, data, name="loop.json"):
        path = self.dir / name
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(TOOL), *args],
            capture_output=True, text=True, encoding="utf-8", check=False)

    def test_show_json_prints_resolved_config(self):
        path = self.write({
            "autonomy_level": "autonomous",
            "stop_rules": {"max_rounds": 4, "max_tokens": 500},
            "persistence": {"journal": "state/tasks/demo/loop"},
        })
        proc = self.run_cli("show", str(path), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["autonomy_level"], "autonomous")
        self.assertEqual(data["stop_rules"]["max_rounds"], 4)
        self.assertEqual(data["stop_rules"]["max_tokens"], 500)
        self.assertEqual(data["persistence"]["journal"], "state/tasks/demo/loop")
        self.assertEqual(data["discovery"]["sources"],
                         list(loop_config.DEFAULT_DISCOVERY_SOURCES))

    def test_show_missing_file_prints_defaults_json(self):
        proc = self.run_cli("show", str(self.dir / "missing.json"), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), loop_config.default_config())

    def test_show_human_is_readable(self):
        path = self.write({"autonomy_level": "bounded",
                            "stop_rules": {"max_rounds": 2}})
        proc = self.run_cli("show", str(path))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("autonomy_level: bounded", proc.stdout)
        self.assertIn("stop_rules.max_rounds: 2", proc.stdout)
        self.assertIn("stop_rules.max_tokens: None", proc.stdout)

    def test_validate_json_valid(self):
        path = self.write({"autonomy_level": "bounded"})
        proc = self.run_cli("validate", str(path), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["ok"])
        self.assertTrue(data["valid"])
        self.assertTrue(data["exists"])
        self.assertEqual(data["path"], str(path))
        self.assertEqual(data["autonomy_level"], "bounded")
        self.assertEqual(data["config"]["autonomy_level"], "bounded")

    def test_validate_human_valid(self):
        path = self.write({})
        proc = self.run_cli("validate", str(path))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("valid:", proc.stdout)
        self.assertIn("autonomy_level=review-only", proc.stdout)

    def test_validate_json_invalid_exits_2(self):
        path = self.write({"stop_rules": {"max_rounds": -3}})
        proc = self.run_cli("validate", str(path), "--json")
        self.assertEqual(proc.returncode, 2)
        data = json.loads(proc.stdout)
        self.assertFalse(data["ok"])
        self.assertFalse(data["valid"])
        self.assertIn("stop_rules.max_rounds", data["error"])
        self.assertEqual(proc.stderr, "")

    def test_validate_human_invalid_exits_2(self):
        path = self.write({"unknown_section": {}})
        proc = self.run_cli("validate", str(path))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("loop-config failed:", proc.stderr)
        self.assertIn("unknown_section", proc.stderr)
        self.assertEqual(proc.stdout, "")

    def test_show_json_invalid_json_file_exits_2(self):
        path = self.dir / "broken.json"
        path.write_text("{oops", encoding="utf-8")
        proc = self.run_cli("show", str(path), "--json")
        self.assertEqual(proc.returncode, 2)
        data = json.loads(proc.stdout)
        self.assertFalse(data["ok"])
        self.assertIn("JSON", data["error"])
        self.assertIn(str(path), data["error"])

    def test_validate_missing_file_reports_defaults_valid(self):
        proc = self.run_cli("validate", str(self.dir / "missing.json"), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["ok"])
        self.assertFalse(data["exists"])
        self.assertEqual(data["config"], loop_config.default_config())


if __name__ == "__main__":
    unittest.main()
