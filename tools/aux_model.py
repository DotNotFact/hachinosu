"""aux_model.py - resolve the model for auxiliary calls under the free-only policy.

Priority order: this model > agent.aux_model > agent.model.
A model is allowed only when it is local (basalt/...) or present in
state/models/registry.json under openrouter_free. Paid, unknown or unclear
models raise ValueError; a missing/invalid registry fails closed.

CLI:
  python tools/aux_model.py resolve --this-model basalt/qwen4-35b-a3b --json
  python tools/aux_model.py resolve --agent-json '{"aux_model": "basalt/mistral5"}'
  python tools/aux_model.py resolve --agent-config agent.json --registry PATH
Exit: 0 resolved, 2 input or free-only policy error.
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REGISTRY_RELATIVE = Path("state") / "models" / "registry.json"
LOCAL_PREFIX = "basalt/"


def _model_value(value, name):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"invalid {name}")
    text = value.strip()
    if not text:
        return None
    if any(character.isspace() or ord(character) < 32 or ord(character) == 127
           for character in text):
        raise ValueError(f"invalid {name}")
    return text


def _require_model(value, name="model"):
    text = _model_value(value, name)
    if text is None:
        raise ValueError(f"invalid {name}")
    return text


def load_registry(root=ROOT, registry_path=None):
    root = Path(root)
    path = Path(registry_path) if registry_path is not None else REGISTRY_RELATIVE
    if not path.is_absolute():
        path = root / path
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ValueError("model registry not found") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError("invalid model registry") from exc
    if not isinstance(data, dict):
        raise ValueError("invalid model registry")
    free = data.get("openrouter_free")
    if not isinstance(free, list) or not all(isinstance(item, str) and item.strip() for item in free):
        raise ValueError("invalid model registry")
    basalt = data.get("basalt", [])
    if not isinstance(basalt, list):
        raise ValueError("invalid model registry")
    for row in basalt:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip():
            raise ValueError("invalid model registry")
    return data


def _registry_sets(registry):
    if not isinstance(registry, dict):
        raise ValueError("invalid model registry")
    free = registry.get("openrouter_free")
    if not isinstance(free, list) or not all(isinstance(item, str) and item.strip() for item in free):
        raise ValueError("invalid model registry")
    basalt = registry.get("basalt", [])
    if not isinstance(basalt, list):
        raise ValueError("invalid model registry")
    free_set = {item.strip() for item in free}
    basalt_set = set()
    for row in basalt:
        if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"].strip():
            basalt_set.add(row["id"].strip())
    return free_set, basalt_set


def _variants(model):
    parts = model.split("/")
    return {"/".join(parts[index:]) for index in range(len(parts))}


def model_kind(model, registry):
    model = _require_model(model)
    if model.lower().startswith(LOCAL_PREFIX):
        return "local"
    free, basalt = _registry_sets(registry)
    variants = _variants(model)
    if variants & free:
        return "free"
    if variants & basalt:
        return "local"
    return "paid"


def is_free_model(model, registry):
    try:
        return model_kind(model, registry) in ("local", "free")
    except ValueError:
        return False


def require_free_model(model, registry):
    model = _require_model(model)
    kind = model_kind(model, registry)
    if kind not in ("local", "free"):
        raise ValueError(f"paid model is forbidden by free-only policy: {model}")
    return {"model": model, "kind": kind}


def resolve_aux_model_detail(this_model=None, agent=None, root=ROOT, registry=None,
                              registry_path=None):
    if agent is None:
        agent = {}
    if not isinstance(agent, dict):
        raise ValueError("invalid agent config")
    candidates = (
        ("this_model", this_model),
        ("agent.aux_model", agent.get("aux_model")),
        ("agent.model", agent.get("model")),
    )
    chosen = None
    source = None
    for name, value in candidates:
        model = _model_value(value, name)
        if model is not None:
            chosen = model
            source = name
            break
    if chosen is None:
        raise ValueError("no model configured")
    if registry is not None and registry_path is not None:
        raise ValueError("registry and registry_path are mutually exclusive")
    if chosen.lower().startswith(LOCAL_PREFIX):
        return {"model": chosen, "source": source, "kind": "local"}
    if registry is None:
        registry = load_registry(root=root, registry_path=registry_path)
    checked = require_free_model(chosen, registry)
    return {"model": checked["model"], "source": source, "kind": checked["kind"]}


def resolve_aux_model(this_model=None, agent=None, root=ROOT, registry=None,
                       registry_path=None):
    return resolve_aux_model_detail(
        this_model, agent, root=root, registry=registry,
        registry_path=registry_path)["model"]


def resolve_model(this_model=None, agent=None, root=ROOT, registry=None,
                   registry_path=None):
    return resolve_aux_model(this_model, agent, root=root, registry=registry,
                              registry_path=registry_path)


def _json_source(value):
    if value == "-":
        return json.loads(sys.stdin.read())
    text = value.strip()
    if text.startswith("{") or text.startswith("["):
        return json.loads(text)
    path = Path(value)
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8-sig"))
    return json.loads(text)


def main(argv=None):
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "resolve":
        raw_argv = raw_argv[1:]
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--this-model")
    parser.add_argument("--agent-json", "--agent", dest="agent_json")
    parser.add_argument("--agent-config")
    parser.add_argument("--registry")
    parser.add_argument("--root", default=".")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(raw_argv)
    try:
        if args.agent_json is not None and args.agent_config is not None:
            raise ValueError("agent_json and agent_config are mutually exclusive")
        if args.agent_json is not None:
            agent = _json_source(args.agent_json)
        elif args.agent_config is not None:
            agent = _json_source(args.agent_config)
        else:
            agent = {}
        detail = resolve_aux_model_detail(
            args.this_model, agent, root=args.root, registry_path=args.registry)
    except (OSError, TypeError, ValueError) as exc:
        print(f"aux_model failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(detail, ensure_ascii=False))
    else:
        print(detail["model"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
