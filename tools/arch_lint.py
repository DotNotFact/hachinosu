"""Architecture lint for tools/, scripts/ and tests/ (Python AST, stdlib only).

Checks:
- imports are stdlib or local modules from tools/scripts/tests;
- skills/ and templates/ are not imported;
- tools/ and scripts/ do not import tests;
- subprocess calls must pass shell=False; os.system/os.popen are forbidden.

CLI: python tools\\arch_lint.py [--root DIR] [--json]
Exit: 0 clean, 1 findings, 2 input error.
"""
import argparse
import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCAN_DIRS = ("tools", "scripts", "tests")
STDLIB = set(getattr(sys, "stdlib_module_names", ()))
LOCAL_DIRS = ("tools", "scripts", "tests")


def local_modules(root):
    names = set()
    for folder in LOCAL_DIRS:
        base = Path(root) / folder
        if base.is_dir():
            for path in base.glob("*.py"):
                names.add(path.stem.replace("-", "_"))
    return names


def _call_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _call_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def lint_file(path, root, locals_):
    relative = path.relative_to(root).as_posix()
    try:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    except (OSError, SyntaxError, UnicodeDecodeError) as exc:
        return [{"file": relative, "line": 0, "rule": "parse-error", "evidence": type(exc).__name__}]
    findings = []
    folder = Path(relative).parts[0] if Path(relative).parts else ""

    def check_import(name, line):
        root_name = (name or "").split(".")[0]
        if not root_name:
            return
        if root_name in ("skills", "templates"):
            findings.append({"file": relative, "line": line, "rule": "forbidden-import",
                             "evidence": name})
            return
        if folder in ("tools", "scripts") and (root_name == "tests" or root_name.startswith("test_")):
            findings.append({"file": relative, "line": line, "rule": "tools-import-tests",
                             "evidence": name})
            return
        if root_name not in STDLIB and root_name not in locals_:
            findings.append({"file": relative, "line": line, "rule": "non-stdlib-import",
                             "evidence": name})

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                check_import(alias.name, node.lineno)
        elif isinstance(node, ast.ImportFrom):
            if not node.level:
                check_import(node.module or "", node.lineno)
        elif isinstance(node, ast.Call):
            name = _call_name(node.func)
            if name in ("os.system", "os.popen"):
                findings.append({"file": relative, "line": node.lineno, "rule": "forbidden-call",
                                 "evidence": name})
            elif name in ("subprocess.run", "subprocess.Popen", "subprocess.call",
                           "subprocess.check_call", "subprocess.check_output"):
                for keyword in node.keywords:
                    if keyword.arg == "shell" and isinstance(keyword.value, ast.Constant) \
                            and keyword.value.value is True:
                        findings.append({"file": relative, "line": node.lineno,
                                         "rule": "shell-true", "evidence": name})
    return findings


def lint(root=ROOT):
    root = Path(root).resolve()
    locals_ = local_modules(root)
    findings = []
    files = 0
    for folder in SCAN_DIRS:
        base = root / folder
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if any(part in ("__pycache__", ".venv", "venv") for part in path.parts):
                continue
            files += 1
            findings.extend(lint_file(path, root, locals_))
    return {"files": files, "findings": findings}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = lint(args.root)
    except (OSError, ValueError) as exc:
        print(f"arch-lint failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        for finding in result["findings"]:
            print(f"{finding['file']}:{finding['line']}: {finding['rule']}: {finding['evidence']}")
        print(f"arch-lint: файлов {result['files']}, находок {len(result['findings'])}")
    return 1 if result["findings"] else 0


if __name__ == "__main__":
    sys.exit(main())
