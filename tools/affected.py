#!/usr/bin/env python3
"""Select affected tests by building an import graph of tests/test_*.py.

Tracked dependencies:
- import / from-import of local modules in tools/, scripts/ and tests/;
- sys.path.insert/append with statically evaluable paths (e.g. tools/);
- runpy.run_path and importlib.util.spec_from_file_location with literal or
  statically evaluable path expressions;
- importlib.import_module / __import__ with literal module names;
- nested code strings containing runpy.run_path('tools/...') or
  spec_from_file_location(..., 'tools/...');
- subprocess argv literals that point to local tools/scripts files.

Without git, without changes, or when a reachable dependency cannot be
resolved statically, the full test set is selected with a reason.

CLI:
  python tools/affected.py [--root DIR] [--base REF] [--json] [--run]
Exit: 0 selection ok (or tests pass with --run), 1 tests failed with --run,
      2 input error.
"""
import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STANDARD = set(getattr(sys, "stdlib_module_names", ()))
LOCAL_DIRS = ("tools", "scripts", "tests")
UNKNOWN = object()
NESTED_CALL = re.compile(
    r"(?:runpy\.run_path|spec_from_file_location)\s*\([^)]*?['\"]([^'\"]+\.py)['\"]"
)
DECLARED_DEPS = re.compile(r"^\s*#\s*affected-deps:\s*(.+)$")
IGNORE_CALL = re.compile(r"#\s*affected-ignore\b")


def _call_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _call_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def _keyword(call, name):
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword.value
    return None


def _local_files(root):
    files = {}
    for folder in LOCAL_DIRS:
        base = Path(root) / folder
        if base.is_dir():
            for path in sorted(base.glob("*.py")):
                if path.is_file():
                    files[path.relative_to(root).as_posix()] = path
    return files


def _module_index(files):
    index = {}
    for rel in files:
        stem = Path(rel).stem
        for name in {stem, stem.replace("-", "_")}:
            index.setdefault(name, set()).add(rel)
    return index


def _test_files(root):
    base = Path(root) / "tests"
    if not base.is_dir():
        return []
    return sorted(path.relative_to(root).as_posix()
                  for path in base.glob("test_*.py") if path.is_file())


def test_files(root):
    """Публичная обёртка: отсортированный список тестовых модулей (posix-пути).

    Внешние потребители (например tools\\frontier_brief.py) используют эту
    функцию, а не приватный `_test_files`.
    """
    return _test_files(root)


def _module_name(rel):
    return ".".join(Path(rel).with_suffix("").parts)


def _normalize_changed(root, paths):
    result = set()
    for item in paths:
        text = str(item).strip()
        if not text:
            continue
        candidate = Path(text)
        if candidate.is_absolute():
            try:
                rel = candidate.resolve(strict=False).relative_to(root).as_posix()
            except (OSError, ValueError):
                continue
        else:
            rel = text.replace("\\", "/")
            while rel.startswith("./"):
                rel = rel[2:]
        if rel:
            result.add(rel)
    return sorted(result)


def _git_env():
    blocked = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX",
               "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"}
    return {key: value for key, value in os.environ.items() if key.upper() not in blocked}


def git_changed_files(root, base="HEAD"):
    root = Path(root).resolve()
    if not shutil.which("git"):
        raise RuntimeError("git executable not found")
    changed = []
    commands = (
        ["diff", "--name-only", "--relative", "-z", base, "--"],
        ["ls-files", "--others", "--exclude-standard", "-z"],
    )
    for args in commands:
        proc = subprocess.run(
            ["git", "-C", str(root), "-c", "core.quotepath=false", *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            shell=False, check=False, env=_git_env(),
        )
        if proc.returncode != 0:
            lines = (proc.stderr or proc.stdout).strip().splitlines()
            raise RuntimeError(lines[0] if lines else f"git exited {proc.returncode}")
        for entry in proc.stdout.split("\0"):
            if entry:
                changed.append(entry.replace("\\", "/"))
    return sorted(set(changed))


class _FileScan:
    def __init__(self, root, path):
        self.root = root
        self.path = path
        self.rel = path.relative_to(root).as_posix()
        self.deps = set()
        self.declared_deps = set()
        self.ignored_lines = set()
        self.unresolved = []
        self.imports = []
        self.sys_paths = []

    def add_unresolved(self, message):
        if message not in self.unresolved:
            self.unresolved.append(message)

    def local_relative(self, value):
        text = str(value).strip()
        if not text:
            return None
        candidate = Path(text)
        if candidate.is_absolute():
            try:
                return candidate.resolve(strict=False).relative_to(self.root).as_posix()
            except (OSError, ValueError):
                return None
        normalized = os.path.normpath(text.replace("\\", "/")).replace("\\", "/")
        if normalized in ("", ".") or normalized == ".." or normalized.startswith("../"):
            return None
        return normalized

    def handle_resolved_path(self, value):
        rel = self.local_relative(value)
        if rel is None:
            return
        top = rel.split("/")[0]
        if (self.root / rel).is_file():
            self.deps.add(rel)
        elif top in LOCAL_DIRS and rel.endswith((".py", ".ps1", ".json", ".jsonl", ".md", ".toml")):
            self.add_unresolved(f"missing local path {rel} in {self.rel}")

    def relative_dir(self, value):
        rel = self.local_relative(value)
        if rel is not None and (self.root / rel).is_dir():
            return rel
        return None

    def eval_path(self, node, env):
        if node is None:
            return UNKNOWN
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (str, int)) and not isinstance(node.value, bool):
                return node.value
            return UNKNOWN
        if isinstance(node, ast.Name):
            if node.id == "__file__":
                return str(self.path)
            return env.get(node.id, UNKNOWN)
        if isinstance(node, ast.JoinedStr):
            parts = []
            for value in node.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    parts.append(value.value)
                elif isinstance(value, ast.FormattedValue):
                    item = self.eval_path(value.value, env)
                    if not isinstance(item, str):
                        return UNKNOWN
                    parts.append(item)
                else:
                    return UNKNOWN
            return "".join(parts)
        if isinstance(node, ast.BinOp):
            left = self.eval_path(node.left, env)
            right = self.eval_path(node.right, env)
            if isinstance(node.op, ast.Div) and isinstance(left, str) and isinstance(right, str):
                return os.path.join(left, right)
            if isinstance(node.op, ast.Add) and isinstance(left, str) and isinstance(right, str):
                return left + right
            return UNKNOWN
        if isinstance(node, ast.Attribute):
            base = self.eval_path(node.value, env)
            if isinstance(base, str):
                if node.attr == "parent":
                    return os.path.dirname(base.rstrip("\\/") or base)
                if node.attr == "name":
                    return os.path.basename(base)
            return UNKNOWN
        if isinstance(node, ast.Subscript):
            if isinstance(node.value, ast.Attribute) and node.value.attr == "parents":
                base = self.eval_path(node.value.value, env)
                index = self.eval_path(node.slice, env)
                if isinstance(base, str) and isinstance(index, int) and index >= 0:
                    current = base
                    for _ in range(index + 1):
                        current = os.path.dirname(current.rstrip("\\/") or current)
                    return current
            return UNKNOWN
        if isinstance(node, ast.Call):
            name = _call_name(node.func)
            if name in ("str", "Path", "pathlib.Path", "PurePath", "pathlib.PurePath",
                        "PureWindowsPath", "pathlib.PureWindowsPath", "WindowsPath",
                        "pathlib.WindowsPath"):
                if not node.args:
                    return "."
                if len(node.args) == 1 and not node.keywords:
                    value = self.eval_path(node.args[0], env)
                    return value if isinstance(value, str) else UNKNOWN
                return UNKNOWN
            if name in ("os.path.join", "posixpath.join", "ntpath.join"):
                values = [self.eval_path(arg, env) for arg in node.args]
                if values and all(isinstance(item, str) for item in values):
                    return os.path.join(*values)
                return UNKNOWN
            path_funcs = {
                "os.path.abspath": os.path.abspath,
                "os.path.realpath": os.path.realpath,
                "os.path.normpath": os.path.normpath,
                "os.path.dirname": os.path.dirname,
                "os.path.basename": os.path.basename,
                "os.path.expanduser": os.path.expanduser,
                "os.path.normcase": os.path.normcase,
                "os.fspath": os.fspath,
            }
            if name in path_funcs and len(node.args) == 1:
                value = self.eval_path(node.args[0], env)
                if isinstance(value, str):
                    return path_funcs[name](value)
                return UNKNOWN
            if isinstance(node.func, ast.Attribute):
                method = node.func.attr
                base = self.eval_path(node.func.value, env)
                if isinstance(base, str):
                    if method == "resolve" and not node.args:
                        return os.path.realpath(base)
                    if method in ("absolute", "abspath") and not node.args:
                        return os.path.abspath(base)
                    if method == "expanduser" and not node.args:
                        return os.path.expanduser(base)
                    if method == "as_posix" and not node.args:
                        return base.replace("\\", "/")
                    if method == "with_name" and len(node.args) == 1:
                        name_value = self.eval_path(node.args[0], env)
                        if isinstance(name_value, str):
                            return os.path.join(os.path.dirname(base), name_value)
                    if method == "joinpath" and node.args:
                        values = [self.eval_path(arg, env) for arg in node.args]
                        if all(isinstance(item, str) for item in values):
                            return os.path.join(base, *values)
                    if method == "with_suffix" and len(node.args) == 1:
                        suffix = self.eval_path(node.args[0], env)
                        if isinstance(suffix, str):
                            return os.path.splitext(base)[0] + suffix
            return UNKNOWN
        return UNKNOWN

    def mentions_local(self, node):
        if node is None:
            return False
        for child in ast.walk(node):
            if isinstance(child, ast.Constant) and isinstance(child.value, str):
                text = child.value.replace("\\", "/").lower()
                if "tools" in text or "scripts" in text:
                    return True
        return False

    def handle_path_arg(self, arg, env, kind):
        if arg is None:
            self.add_unresolved(f"{kind} without path in {self.rel}")
            return
        value = self.eval_path(arg, env)
        if isinstance(value, str):
            self.handle_resolved_path(value)
            return
        if self.declared_deps:
            return
        constants = [child.value for child in ast.walk(arg)
                      if isinstance(child, ast.Constant) and isinstance(child.value, str)]
        if any("tools" in item.lower() or "scripts" in item.lower() for item in constants):
            self.add_unresolved(f"cannot resolve {kind} path in {self.rel}")
        elif not constants:
            self.add_unresolved(f"cannot resolve {kind} path in {self.rel}")

    def inspect_subprocess_arg(self, node, env):
        if isinstance(node, (ast.List, ast.Tuple)):
            for item in node.elts:
                value = self.eval_path(item, env)
                if isinstance(value, str):
                    self.handle_resolved_path(value)
            return
        value = self.eval_path(node, env)
        if isinstance(value, str):
            self.handle_resolved_path(value)

    def handle_call(self, call, env):
        name = _call_name(call.func)
        if name in ("runpy.run_path", "run_path"):
            arg = call.args[0] if call.args else _keyword(call, "path_to_file")
            self.handle_path_arg(arg, env, "runpy.run_path")
        elif name in ("importlib.util.spec_from_file_location", "spec_from_file_location"):
            arg = call.args[1] if len(call.args) > 1 else _keyword(call, "location")
            self.handle_path_arg(arg, env, "spec_from_file_location")
        elif name in ("importlib.import_module", "import_module", "__import__"):
            arg = call.args[0] if call.args else None
            value = self.eval_path(arg, env) if arg is not None else UNKNOWN
            if isinstance(value, str):
                self.imports.append((value, [], 0))
            elif call.lineno not in self.ignored_lines:
                self.add_unresolved(f"dynamic import in {self.rel}")
        elif name in ("sys.path.insert", "sys.path.append"):
            if name == "sys.path.insert":
                arg = call.args[1] if len(call.args) > 1 else None
            else:
                arg = call.args[0] if call.args else None
            value = self.eval_path(arg, env) if arg is not None else UNKNOWN
            if isinstance(value, str):
                rel = self.relative_dir(value)
                if rel is not None:
                    self.sys_paths.append(rel)
            elif self.mentions_local(arg):
                self.add_unresolved(f"dynamic sys.path entry in {self.rel}")
        elif name.startswith("subprocess.") and call.args:
            self.inspect_subprocess_arg(call.args[0], env)

    def inspect_expr(self, node, env):
        if node is None:
            return
        for child in ast.walk(node):
            if isinstance(child, ast.Call):
                self.handle_call(child, env)

    def scan_nested_strings(self, tree):
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                for match in NESTED_CALL.finditer(node.value):
                    rel = self.local_relative(match.group(1))
                    if rel is not None and (self.root / rel).is_file():
                        self.deps.add(rel)

    def scan_declared_deps(self, source):
        """Explicit `# affected-deps: tools/a.py tools/b.py` for dynamic loaders."""
        for line in source.splitlines():
            match = DECLARED_DEPS.search(line)
            if not match:
                continue
            for token in match.group(1).split():
                rel = self.local_relative(token)
                if rel is None or not (self.root / rel).is_file():
                    self.add_unresolved(f"affected-deps not found: {token} in {self.rel}")
                else:
                    self.deps.add(rel)
                    self.declared_deps.add(rel)

    def walk_block(self, statements, env):
        for stmt in statements:
            self.handle_stmt(stmt, env)

    def handle_stmt(self, stmt, env):
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in stmt.decorator_list:
                self.inspect_expr(decorator, env)
            for default in list(stmt.args.defaults) + [d for d in stmt.args.kw_defaults if d]:
                self.inspect_expr(default, env)
            self.walk_block(stmt.body, dict(env))
        elif isinstance(stmt, ast.ClassDef):
            self.walk_block(stmt.body, dict(env))
        elif isinstance(stmt, ast.Assign):
            self.inspect_expr(stmt.value, env)
            value = self.eval_path(stmt.value, env)
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    if value is UNKNOWN:
                        env.pop(target.id, None)
                    else:
                        env[target.id] = value
        elif isinstance(stmt, ast.AnnAssign):
            if stmt.value is not None:
                self.inspect_expr(stmt.value, env)
                value = self.eval_path(stmt.value, env)
                if isinstance(stmt.target, ast.Name):
                    if value is UNKNOWN:
                        env.pop(stmt.target.id, None)
                    else:
                        env[stmt.target.id] = value
        elif isinstance(stmt, ast.AugAssign):
            self.inspect_expr(stmt, env)
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                self.imports.append((alias.name, [], 0))
        elif isinstance(stmt, ast.ImportFrom):
            self.imports.append((stmt.module or "", [a.name for a in stmt.names], stmt.level))
        elif isinstance(stmt, ast.If):
            self.inspect_expr(stmt.test, env)
            self.walk_block(stmt.body, dict(env))
            self.walk_block(stmt.orelse, dict(env))
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            self.inspect_expr(stmt.iter, env)
            self.walk_block(stmt.body, dict(env))
            self.walk_block(stmt.orelse, dict(env))
        elif isinstance(stmt, ast.While):
            self.inspect_expr(stmt.test, env)
            self.walk_block(stmt.body, dict(env))
            self.walk_block(stmt.orelse, dict(env))
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                self.inspect_expr(item.context_expr, env)
            self.walk_block(stmt.body, dict(env))
        elif isinstance(stmt, ast.Try):
            self.walk_block(stmt.body, dict(env))
            for handler in stmt.handlers:
                self.walk_block(handler.body, dict(env))
            self.walk_block(stmt.orelse, dict(env))
            self.walk_block(stmt.finalbody, dict(env))
        elif isinstance(stmt, ast.Match):
            self.inspect_expr(stmt.subject, env)
            for case in stmt.cases:
                self.walk_block(case.body, dict(env))
        else:
            for child in ast.iter_child_nodes(stmt):
                if isinstance(child, ast.expr):
                    self.inspect_expr(child, env)
                elif isinstance(child, ast.stmt):
                    self.handle_stmt(child, env)

    def scan(self):
        try:
            source = self.path.read_text(encoding="utf-8-sig")
            tree = ast.parse(source, filename=str(self.path))
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            self.add_unresolved(f"cannot parse {self.rel}: {type(exc).__name__}")
            return self
        self.scan_nested_strings(tree)
        self.scan_declared_deps(source)
        self.ignored_lines = {number for number, line in enumerate(source.splitlines(), 1)
                               if IGNORE_CALL.search(line)}
        self.walk_block(tree.body, {"__file__": str(self.path)})
        return self


def resolve_import(root, current_rel, module, names, level, files, index):
    deps = set()
    problems = []
    if level:
        base = Path(current_rel).parent
        for _ in range(level - 1):
            base = base.parent
        parts = [part for part in (module or "").split(".") if part]
        if parts:
            cand = (base / Path(*parts)).with_suffix(".py").as_posix()
            if cand in files:
                deps.add(cand)
        for name in names:
            if name == "*":
                continue
            cand = (base / f"{name}.py").as_posix()
            if cand in files:
                deps.add(cand)
        return deps, problems
    parts = [part for part in (module or "").split(".") if part]
    if not parts:
        return deps, problems
    root_name = parts[0]
    if root_name in STANDARD or root_name == "__future__":
        return deps, problems
    if root_name in LOCAL_DIRS:
        if len(parts) > 1:
            cand = Path(*parts).with_suffix(".py").as_posix()
            if cand in files:
                deps.add(cand)
            else:
                problems.append(f"unresolved import {module} in {current_rel}")
        else:
            for name in names:
                if name == "*":
                    continue
                cand = f"{root_name}/{name}.py"
                if cand in files:
                    deps.add(cand)
                else:
                    problems.append(f"unresolved import {root_name}.{name} in {current_rel}")
            if not names:
                problems.append(f"unresolved import {module} in {current_rel}")
        return deps, problems
    if root_name in index:
        deps |= index[root_name]
        return deps, problems
    problems.append(f"unresolved import {module} in {current_rel}")
    return deps, problems


def build_graph(root):
    root = Path(root).resolve()
    files = _local_files(root)
    index = _module_index(files)
    scans = {rel: _FileScan(root, path).scan() for rel, path in files.items()}
    for rel, scan in scans.items():
        for module, names, level in scan.imports:
            deps, problems = resolve_import(root, rel, module, names, level, files, index)
            scan.deps |= deps
            for problem in problems:
                scan.add_unresolved(problem)
    return scans


def _full_report(base, tests, changed, reason, unresolved=None):
    return {
        "schema": 1,
        "mode": "full",
        "base": base,
        "reason": reason,
        "changed_files": sorted(changed),
        "tests": tests,
        "test_modules": [_module_name(test) for test in tests],
        "unresolved": list(unresolved or []),
    }


def analyze_repo(root, changed_files=None, base="HEAD"):
    root = Path(root).resolve()
    tests = _test_files(root)
    if changed_files is None:
        try:
            changed = git_changed_files(root, base)
        except (OSError, RuntimeError) as exc:
            return _full_report(base, tests, [], f"git unavailable: {exc}")
    else:
        changed = _normalize_changed(root, changed_files)
    if not changed:
        return _full_report(base, tests, [], "no changes")
    scans = build_graph(root)
    closures = {}
    problems = []
    for test in tests:
        seen = set()
        stack = [test]
        while stack:
            current = stack.pop()
            scan = scans.get(current)
            if scan is None:
                if not (root / current).is_file():
                    problems.append(f"missing dependency {current}")
                continue
            for message in scan.unresolved:
                problems.append(message)
            for dep in scan.deps:
                if dep not in seen:
                    seen.add(dep)
                    stack.append(dep)
        closures[test] = seen
    if problems:
        unique = sorted(set(problems))
        return _full_report(base, tests, changed,
                            "unresolved dependency: " + unique[0], unique)
    changed_set = set(changed)
    affected = sorted(test for test in tests
                      if test in changed_set or bool(closures[test] & changed_set))
    return {
        "schema": 1,
        "mode": "affected",
        "base": base,
        "reason": None,
        "changed_files": changed,
        "tests": affected,
        "test_modules": [_module_name(test) for test in affected],
        "unresolved": [],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--base", default="HEAD")
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--run", action="store_true",
                        help="run the selected tests with python -m unittest")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    if not root.is_dir():
        print(f"affected: root is not a directory: {root}", file=sys.stderr)
        return 2
    if not args.base.strip():
        print("affected: --base must not be empty", file=sys.stderr)
        return 2
    report = analyze_repo(root, base=args.base)
    if args.run:
        modules = report["test_modules"]
        if not modules:
            if args.as_json:
                payload = {**report, "ran": [], "stdout": "", "stderr": "", "exit_code": 0}
                print(json.dumps(payload, ensure_ascii=False))
            else:
                print("affected: no tests to run", file=sys.stderr)
            return 0
        cmd = [sys.executable, "-B", "-m", "unittest", *modules]
        if args.as_json:
            proc = subprocess.run(
                cmd, cwd=root, capture_output=True, text=True, encoding="utf-8",
                errors="replace", shell=False, check=False, env=_git_env())
            payload = {**report, "ran": modules, "stdout": proc.stdout,
                       "stderr": proc.stderr, "exit_code": proc.returncode}
            print(json.dumps(payload, ensure_ascii=False))
            return 0 if proc.returncode == 0 else 1
        proc = subprocess.run(cmd, cwd=root, shell=False, check=False, env=_git_env())
        return 0 if proc.returncode == 0 else 1
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        if report["mode"] == "full":
            print(f"affected: full run ({report['reason']})", file=sys.stderr)
        for module in report["test_modules"]:
            print(module)
    return 0


if __name__ == "__main__":
    sys.exit(main())
