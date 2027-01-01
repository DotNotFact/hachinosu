#!/usr/bin/env python3
"""Golden prompt surface: deterministic render and SHA-256 of prompt templates.

Surfaces:
  compaction.hook_summary   - tools/compaction.py::hook_summary
  development.draft         - tools/development.py::draft (initial + review prompts)
  eval-run.judge_prompt     - tools/eval-run.py::judge_prompt
  perpetual.lane_reviewer   - tools/perpetual.py::lane_reviewer prompt
  pipeline.INSTRUCTIONS     - tools/pipeline.py::INSTRUCTIONS
  pipeline.TEAMS            - tools/pipeline.py::TEAMS

The render uses only temporary fixtures and a fake in-process HTTP connection:
no network, no model calls and no writes to the repository.

CLI:
  python tools/prompt_surface.py            print surface hashes
  python tools/prompt_surface.py --json     JSON with hashes and previews
  python tools/prompt_surface.py --check    compare with tests/golden/prompt-surface.sha256
  python tools/prompt_surface.py --update   rewrite golden after review
Exit: 0 ok, 1 golden mismatch, 2 error.
"""
import argparse
import hashlib
import http.client
import importlib.util
import json
import re
import sys
import tempfile
from pathlib import Path

# affected-deps: tools/eval-run.py tools/development.py tools/perpetual.py tools/compaction.py tools/pipeline.py

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = ROOT / "tests" / "golden" / "prompt-surface.sha256"
SURFACES = (
    "compaction.hook_summary",
    "development.draft",
    "eval-run.judge_prompt",
    "perpetual.lane_reviewer",
    "pipeline.INSTRUCTIONS",
    "pipeline.TEAMS",
)
_MODULES = {}


def tool_module(name, root=ROOT):
    path = (Path(root) / "tools" / name).resolve()
    if not path.is_file():
        raise ValueError(f"tool module not found: {path}")
    key = str(path)
    if key not in _MODULES:
        tools = str(path.parent)
        if tools not in sys.path:
            sys.path.insert(0, tools)
        module_name = "_prompt_surface_" + re.sub(r"\W", "_", path.name)
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            raise ValueError(f"cannot load tool module: {path}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _MODULES[key] = module
    return _MODULES[key]


def _display(path):
    try:
        return Path(path).resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def _render_constants(value):
    return json.dumps(value, ensure_ascii=False, indent=1, sort_keys=True)


def _judge_prompt(root):
    module = tool_module("eval-run.py", root)
    case = {
        "expected": ["Ответ называет файл и строку", "Тест подтверждает правку"],
        "fail": ["Выдуманный путь без проверки"],
    }
    return module.judge_prompt(case, "Ответ проверяемого агента (демо).")


def _draft_prompt(root):
    module = tool_module("development.py", root)
    with tempfile.TemporaryDirectory(prefix="prompt-surface-draft-") as tmp:
        base = Path(tmp).resolve()
        target = base / "tools" / "sample.py"
        target.parent.mkdir(parents=True)
        source = "value = 1\n"
        target.write_text(source, encoding="utf-8")
        job = {
            "path": "tools/sample.py",
            "start": 1,
            "end": 1,
            "goal": "Return 2 instead of 1",
            "sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
        }
        prompts = []

        class Supervisor:
            def __init__(self):
                self.files_loaded = set()
                self.calls = 0

            def group(self, items, max_tokens=None, budget=None):
                prompts.extend(items)
                self.calls += 1
                if self.calls == 1:
                    return ["value = 2\n", "value = 2\n"]
                return ["YES"]

            def save(self, **kwargs):
                return None

            def check(self):
                return None

        module.draft(Supervisor(), base, job)
        return "\n\n=== PROMPT ===\n\n".join(prompts)


def _lane_reviewer_prompt(root):
    module = tool_module("perpetual.py", root)
    with tempfile.TemporaryDirectory(prefix="prompt-surface-review-") as tmp:
        base = Path(tmp).resolve()
        wiki = base / "wiki"
        wiki.mkdir()
        (wiki / "sample.md").write_text(
            "# Sample\n\nДемонстрационный файл для golden prompt surface.\n",
            encoding="utf-8")
        captured = {}
        response = json.dumps({
            "verdict": "ok-with-proof",
            "findings": [{"severity": "МЕЛ", "claim": "демо", "evidence": "фикстура"}],
        }, ensure_ascii=False).encode("utf-8")

        class FakeResponse:
            status = 200

            def read(self, limit=None):
                return response

            def close(self):
                return None

        class FakeConnection:
            def __init__(self, host, port, timeout=None):
                self.host, self.port, self.timeout = host, port, timeout

            def connect(self):
                return None

            def request(self, method, url, body=None, headers=None):
                captured["body"] = body

            def getresponse(self):
                return FakeResponse()

            def close(self):
                return None

        old_root = module.ROOT
        old_connection = http.client.HTTPConnection
        try:
            module.ROOT = base
            http.client.HTTPConnection = FakeConnection
            module.lane_reviewer(0, "golden-model", timeout=1)
        finally:
            http.client.HTTPConnection = old_connection
            module.ROOT = old_root
        if "body" not in captured:
            raise ValueError("lane_reviewer did not build a request")
        body = json.loads(captured["body"].decode("utf-8"))
        return body["messages"][0]["content"]


def _hook_summary(root):
    module = tool_module("compaction.py", root)
    with tempfile.TemporaryDirectory(prefix="prompt-surface-checkpoint-") as tmp:
        base = Path(tmp).resolve()
        output = base / "state" / "checkpoints" / "demo"
        metadata = {
            "created": "2026-01-01T00:00:00Z",
            "source_sha256": "0" * 64,
            "cut": 2,
            "protected": [{"path": "AGENTS.md", "sha256": "abcdef123456" + "0" * 52}],
            "normalized_messages": 4,
            "tail_messages": 2,
            "extracted_identifiers": 3,
        }
        return module.hook_summary(output, metadata, base)


def render_surfaces(root=ROOT):
    root = Path(root)
    pipeline = tool_module("pipeline.py", root)
    renders = {
        "compaction.hook_summary": _hook_summary(root),
        "development.draft": _draft_prompt(root),
        "eval-run.judge_prompt": _judge_prompt(root),
        "perpetual.lane_reviewer": _lane_reviewer_prompt(root),
        "pipeline.INSTRUCTIONS": _render_constants(list(pipeline.INSTRUCTIONS)),
        "pipeline.TEAMS": _render_constants([list(team) for team in pipeline.TEAMS]),
    }
    missing = set(SURFACES) - set(renders)
    if missing:
        raise ValueError(f"surface missing: {sorted(missing)}")
    return {name: renders[name] for name in SURFACES}


def digests(surfaces):
    return {name: hashlib.sha256(text.encode("utf-8")).hexdigest()
            for name, text in surfaces.items()}


def render_golden(hashes):
    return "".join(f"{hashes[name]}  {name}\n" for name in sorted(hashes))


def parse_golden(text):
    result = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            raise ValueError(f"invalid golden line: {raw[:80]}")
        name = parts[1].strip()
        if not name or name in result:
            raise ValueError(f"invalid or duplicate surface name: {name[:80]}")
        result[name] = parts[0]
    if not result:
        raise ValueError("golden file is empty")
    return result


def compare(actual, expected):
    problems = []
    for name in sorted(set(actual) | set(expected)):
        if name not in expected:
            problems.append(f"missing in golden: {name} {actual[name]}")
        elif name not in actual:
            problems.append(f"stale in golden: {name} {expected[name]}")
        elif actual[name] != expected[name]:
            problems.append(
                f"changed: {name} golden {expected[name]} current {actual[name]}")
    return problems


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true",
                       help="compare with the golden file")
    mode.add_argument("--update", action="store_true",
                       help="rewrite the golden file after review")
    parser.add_argument("--golden", default=None,
                         help="golden file (default: tests/golden/prompt-surface.sha256)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)
    try:
        golden_path = Path(args.golden) if args.golden else GOLDEN
        if not golden_path.is_absolute():
            golden_path = Path.cwd() / golden_path
        surfaces = render_surfaces(ROOT)
        hashes = digests(surfaces)
        if args.update:
            golden_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = golden_path.with_name(golden_path.name + ".tmp")
            temporary.write_bytes(render_golden(hashes).encode("utf-8"))
            temporary.replace(golden_path)
            warning = ("WARNING: golden prompt surface updated; review (ревью) "
                       "the prompt diff before committing: "
                       "python tools/prompt_surface.py --check")
            print(warning, file=sys.stderr)
            if args.json:
                print(json.dumps({"golden": _display(golden_path), "surfaces": hashes,
                                   "updated": True, "warning": warning},
                                  ensure_ascii=False))
            else:
                print(f"prompt-surface: wrote {len(hashes)} surfaces to "
                      f"{_display(golden_path)}")
            return 0
        if args.check:
            if not golden_path.is_file():
                raise ValueError(f"golden file not found: {golden_path}")
            try:
                expected = parse_golden(golden_path.read_text(encoding="utf-8"))
            except UnicodeDecodeError as exc:
                raise ValueError(f"cannot decode golden file: {exc}") from exc
            problems = compare(hashes, expected)
            if args.json:
                print(json.dumps({"golden": _display(golden_path),
                                   "in_sync": not problems,
                                   "surfaces": hashes,
                                   "problems": problems}, ensure_ascii=False))
            elif problems:
                print(f"prompt-surface: golden mismatch ({len(problems)}): "
                      f"{_display(golden_path)}")
                for problem in problems:
                    print(problem)
                print("Review (ревью) prompt changes, then run: "
                      "python tools/prompt_surface.py --update")
            else:
                print(f"prompt-surface: in sync ({len(hashes)} surfaces): "
                      f"{_display(golden_path)}")
            return 1 if problems else 0
        result = {"surfaces": hashes, "golden": _display(golden_path),
                  "preview": {name: surfaces[name][:120] for name in SURFACES}}
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=1))
        else:
            for name in SURFACES:
                print(f"{hashes[name]}  {name}")
        return 0
    except (OSError, ValueError, TypeError, KeyError, AttributeError,
            ImportError, SyntaxError) as error:
        print(f"prompt-surface failed: {type(error).__name__}: {error}",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
