import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "aux_model.py"
spec = importlib.util.spec_from_file_location("aux_model", TOOL)
aux_model = importlib.util.module_from_spec(spec)
spec.loader.exec_module(aux_model)

FREE_MODEL = "z-ai/glm-5.3:free"
LOCAL_MODEL = "basalt/qwen4-35b-a3b"


def write_registry(root, free=None, basalt=None):
    path = Path(root) / "state" / "models" / "registry.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "schema": 1,
        "policy": {"free_only": True, "paid_calls": 0},
        "openrouter_free": [FREE_MODEL] if free is None else free,
        "basalt": ([{"id": "qwen4-35b-a3b", "loaded": True, "context": 524288}]
                   if basalt is None else basalt),
    }
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


class AuxModelTests(unittest.TestCase):
    def test_priority_order_this_model_aux_model_agent_model(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            write_registry(root)
            first = aux_model.resolve_aux_model_detail(
                this_model=LOCAL_MODEL,
                agent={"aux_model": FREE_MODEL, "model": "subq-savant-1.5"},
                root=root)
            self.assertEqual(first, {"model": LOCAL_MODEL, "source": "this_model", "kind": "local"})
            second = aux_model.resolve_aux_model_detail(
                this_model=None,
                agent={"aux_model": FREE_MODEL, "model": LOCAL_MODEL},
                root=root)
            self.assertEqual(second, {"model": FREE_MODEL, "source": "agent.aux_model", "kind": "free"})
            third = aux_model.resolve_aux_model_detail(
                this_model="",
                agent={"aux_model": "   ", "model": LOCAL_MODEL},
                root=root)
            self.assertEqual(third, {"model": LOCAL_MODEL, "source": "agent.model", "kind": "local"})
            self.assertEqual(aux_model.resolve_model(
                agent={"aux_model": "openrouter/" + FREE_MODEL}, root=root), "openrouter/" + FREE_MODEL)

    def test_explicit_registry_dict_is_used_when_no_file_exists(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            registry = {"openrouter_free": [FREE_MODEL], "basalt": []}
            self.assertEqual(aux_model.resolve_aux_model(
                agent={"aux_model": FREE_MODEL}, root=root, registry=registry), FREE_MODEL)
            self.assertEqual(aux_model.resolve_aux_model(
                this_model=LOCAL_MODEL, root=root), LOCAL_MODEL)

    def test_paid_and_unknown_models_are_refused(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            write_registry(root)
            registry = aux_model.load_registry(root)
            for paid in ("subq-savant-1.5", "subq/savant-1.5", "acme/paid-model",
                          "z-ai/glm-5.3:free-extra"):
                with self.subTest(paid=paid):
                    self.assertFalse(aux_model.is_free_model(paid, registry))
                    with self.assertRaises(ValueError) as caught:
                        aux_model.resolve_aux_model(
                            this_model=paid, agent={"aux_model": LOCAL_MODEL}, root=root)
                    message = str(caught.exception)
                    self.assertIn("paid", message)
                    self.assertIn("forbidden", message)
                    self.assertIn("free-only", message)
            with self.assertRaises(ValueError):
                aux_model.resolve_aux_model(agent={"aux_model": "subq-savant-1.5"}, root=root)
            with self.assertRaises(ValueError):
                aux_model.resolve_aux_model(agent={"model": "acme/paid-model"}, root=root)
            self.assertEqual(aux_model.require_free_model(LOCAL_MODEL, registry),
                             {"model": LOCAL_MODEL, "kind": "local"})
            self.assertEqual(aux_model.require_free_model(FREE_MODEL, registry),
                             {"model": FREE_MODEL, "kind": "free"})
            self.assertEqual(aux_model.require_free_model(
                "openrouter/" + FREE_MODEL, registry),
                {"model": "openrouter/" + FREE_MODEL, "kind": "free"})

    def test_registry_missing_or_broken_fails_closed_for_non_local(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            with self.assertRaises(ValueError) as caught:
                aux_model.resolve_aux_model(agent={"aux_model": FREE_MODEL}, root=root)
            self.assertIn("registry", str(caught.exception))
            path = write_registry(root)
            for content in ("not json", "[]", '{"openrouter_free": "x"}',
                             '{"openrouter_free": [1]}',
                             '{"openrouter_free": [], "basalt": [{"id": ""}]}'):
                with self.subTest(content=content[:30]):
                    path.write_text(content, encoding="utf-8")
                    with self.assertRaises(ValueError):
                        aux_model.resolve_aux_model(agent={"aux_model": FREE_MODEL}, root=root)
            self.assertTrue(aux_model.is_free_model(LOCAL_MODEL, None))

    def test_invalid_configuration_is_rejected(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            write_registry(root)
            with self.assertRaises(ValueError):
                aux_model.resolve_aux_model(agent=["not", "a", "dict"], root=root)
            with self.assertRaises(ValueError):
                aux_model.resolve_aux_model(agent={}, root=root)
            with self.assertRaises(ValueError):
                aux_model.resolve_aux_model(this_model=123, root=root)
            with self.assertRaises(ValueError):
                aux_model.resolve_aux_model(this_model="basalt/ bad", root=root)
            with self.assertRaises(ValueError):
                aux_model.resolve_aux_model(this_model=FREE_MODEL, root=root,
                                             registry={"openrouter_free": [FREE_MODEL]},
                                             registry_path="state/models/registry.json")
            self.assertFalse(aux_model.is_free_model("", None))
            self.assertFalse(aux_model.is_free_model(None, None))

    def test_cli_resolves_and_refuses_paid(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            write_registry(root)
            ok = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(TOOL), "resolve",
                 "--root", str(root), "--this-model", LOCAL_MODEL,
                 "--agent-json", json.dumps({"aux_model": FREE_MODEL}), "--json"],
                capture_output=True, text=True, encoding="utf-8",
                cwd=str(ROOT), check=False)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertEqual(json.loads(ok.stdout),
                             {"model": LOCAL_MODEL, "source": "this_model", "kind": "local"})
            plain = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(TOOL),
                 "--root", str(root), "--agent-json", json.dumps({"aux_model": FREE_MODEL})],
                capture_output=True, text=True, encoding="utf-8",
                cwd=str(ROOT), check=False)
            self.assertEqual(plain.returncode, 0, plain.stderr)
            self.assertEqual(plain.stdout.strip(), FREE_MODEL)
            config = root / "agent.json"
            config.write_text(json.dumps({"aux_model": FREE_MODEL}), encoding="utf-8")
            from_file = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(TOOL), "resolve",
                 "--root", str(root), "--agent-config", str(config), "--json"],
                capture_output=True, text=True, encoding="utf-8",
                cwd=str(ROOT), check=False)
            self.assertEqual(from_file.returncode, 0, from_file.stderr)
            self.assertEqual(json.loads(from_file.stdout)["source"], "agent.aux_model")
            refused = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(TOOL), "resolve",
                 "--root", str(root), "--this-model", "subq-savant-1.5", "--json"],
                capture_output=True, text=True, encoding="utf-8",
                cwd=str(ROOT), check=False)
            self.assertEqual(refused.returncode, 2)
            self.assertEqual(refused.stdout, "")
            self.assertIn("aux_model failed: ValueError", refused.stderr)
            self.assertIn("forbidden", refused.stderr)
            self.assertNotIn("Traceback", refused.stderr)


if __name__ == "__main__":
    unittest.main()
