#!/usr/bin/env python3
"""Style gate: empty catch blocks, TODO in new code and `as unknown` casts.

Rules:
  empty-catch       - PowerShell/JS/TS empty catch blocks and Python `except ...: pass`
  todo-in-new-code  - TODO/FIXME/XXX only in lines added relative to --base
  as-unknown        - `as unknown` in .ts/.tsx files (baseline-managed)

Baseline: tools/style-baseline.json, JSON object
{"version": 1, "entries": ["RULE:path:LINE", ...]}.
Update only after manual review: python tools/style_gate.py --update-baseline

Inline waiver: `style-gate: allow <rule> - <reason>` on the finding line or the
preceding comment line. Waiver file: JSON list of "RULE:path" or "RULE:path:LINE".

CLI:
  python tools/style_gate.py [--base HEAD] [--baseline PATH] [--waivers PATH]
                              [--root DIR] [--json] [--update-baseline]
Exit: 0 clean, 1 findings, 2 gate/input error.
Without a git repository (e.g. an exported kit), --base must be omitted or HEAD
and all files are treated as new.
"""
import argparse
import ast
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

_TOOLS = str(Path(__file__).resolve().parent)
if _TOOLS not in sys.path:
    sys.path.insert(0, _TOOLS)

try:
    import slop_gate
except ImportError as exc:
    slop_gate = None
    _SLOP_IMPORT_ERROR = exc
else:
    _SLOP_IMPORT_ERROR = None

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASELINE = Path("tools/style-baseline.json")
CODE_EXTS = {".py", ".ps1", ".psm1", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"}
CATCH_EXTS = {".ps1", ".psm1", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"}
PS_EXTS = {".ps1", ".psm1"}
TODO_EXTS = CODE_EXTS | {".rs", ".cs"}
TS_EXTS = {".ts", ".tsx"}
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "scratch",
             "projects", "archive", "inbox", "local", ".claude", ".agents",
             "state", "references", "reading"}

TODO_RE = re.compile(r"\b(TODO|FIXME|XXX)\b")
AS_UNKNOWN_RE = re.compile(r"\bas\s+unknown\b")
CATCH_RE = re.compile(r"\bcatch\b\s*(?:\[[^\]\r\n]*\]\s*)?(?:\([^)]*\)\s*)?\{\s*\}")
ALLOW_RE = re.compile(r"style-gate:\s*allow\s+(.*)$", re.IGNORECASE)
EXCEPT_PASS_RE = re.compile(r"^\s*except\b[^:]*:\s*pass\b")
EXCEPT_OPEN_RE = re.compile(r"^\s*except\b[^:]*:\s*$")
PASS_LINE_RE = re.compile(r"^\s*pass\s*(#.*)?$")

# Built-in baseline: the gate's own detector table and its rule fixtures.
SELF_BASELINE = frozenset({
    "empty-catch:tools/style_gate.py",
    "todo-in-new-code:tools/style_gate.py",
    "as-unknown:tools/style_gate.py",
    "empty-catch:tests/test_style_gate.py",
    "todo-in-new-code:tests/test_style_gate.py",
    "as-unknown:tests/test_style_gate.py",
})


def _is_reparse(path):
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _git_env():
    blocked = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX",
               "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"}
    return {key: value for key, value in os.environ.items() if key.upper() not in blocked}


def _git(root, *args, check=False):
    proc = subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotepath=false", *args],
        capture_output=True, encoding="utf-8", errors="replace", env=_git_env(),
    )
    if check and proc.returncode != 0:
        message = (proc.stderr or proc.stdout).strip() or "git failed: " + " ".join(args)
        raise ValueError(message)
    return proc


def is_git_root(root):
    proc = _git(root, "rev-parse", "--is-inside-work-tree")
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def resolve_root(explicit=None):
    if explicit:
        root = Path(explicit).resolve()
        if not root.is_dir():
            raise ValueError(f"root not found: {explicit}")
        return root
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True, encoding="utf-8", errors="replace", env=_git_env(),
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return Path(proc.stdout.strip()).resolve()
    return Path.cwd().resolve()


def _resolve_path(value, root):
    path = Path(value)
    return path if path.is_absolute() else Path(root) / path


def _display_path(path, root):
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return Path(path).as_posix()


def _allowed_rules(line):
    rules = set()
    for match in ALLOW_RE.finditer(line):
        segment = match.group(1)
        if " - " in segment:
            segment = segment.split(" - ", 1)[0]
        for token in re.split(r"[\s,]+", segment):
            token = token.strip().lower()
            if token and re.fullmatch(r"[a-z][a-z0-9-]*", token):
                rules.add(token)
    return rules


def _allowed_for(lines, start, end):
    allowed = set()
    for number in range(start, min(end, len(lines)) + 1):
        if 1 <= number <= len(lines):
            allowed |= _allowed_rules(lines[number - 1])
    if start > 1:
        previous = lines[start - 2].strip()
        if previous.startswith(("#", "//", "/*", "*", "<!--")):
            allowed |= _allowed_rules(lines[start - 2])
    return allowed


def _mask_js(text):
    """Blank comments and replace string contents with 'x', preserving line/column layout."""
    chars = list(text)
    i, n = 0, len(text)
    state = None
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if state is None:
            if ch == "/" and nxt == "/":
                chars[i] = chars[i + 1] = " "
                state = "//"
                i += 2
            elif ch == "/" and nxt == "*":
                chars[i] = chars[i + 1] = " "
                state = "/*"
                i += 2
            elif ch in "'\"`":
                chars[i] = "x"
                state = ch
                i += 1
            else:
                i += 1
        elif state == "//":
            if ch == "\n":
                state = None
            else:
                chars[i] = " "
            i += 1
        elif state == "/*":
            if ch == "*" and nxt == "/":
                chars[i] = chars[i + 1] = " "
                state = None
                i += 2
            else:
                if ch != "\n":
                    chars[i] = " "
                i += 1
        elif ch == "\\":
            if ch != "\n":
                chars[i] = "x"
            if i + 1 < n and text[i + 1] != "\n":
                chars[i + 1] = "x"
            i += 2
        elif ch == state:
            chars[i] = "x"
            state = None
            i += 1
        elif ch == "\n" and state != "`":
            state = None
            i += 1
        else:
            if ch != "\n":
                chars[i] = "x"
            i += 1
    return "".join(chars)


def _mask_powershell(text):
    """Blank # comments and replace quoted string contents with 'x' per line."""
    result = []
    for line in text.splitlines(keepends=True):
        chars = list(line)
        quote = None
        i, n = 0, len(line)
        while i < n:
            ch = line[i]
            if quote is None:
                if ch == "#":
                    for j in range(i, n):
                        if chars[j] != "\n":
                            chars[j] = " "
                    break
                if ch in "'\"":
                    quote = ch
                    chars[i] = "x"
                    i += 1
                else:
                    i += 1
            elif ch == quote:
                if i + 1 < n and line[i + 1] == quote:
                    chars[i] = chars[i + 1] = "x"
                    i += 2
                else:
                    chars[i] = "x"
                    quote = None
                    i += 1
            elif ch == "`" and quote == '"' and i + 1 < n:
                chars[i] = chars[i + 1] = "x"
                i += 2
            else:
                if ch != "\n":
                    chars[i] = "x"
                i += 1
        result.append("".join(chars))
    return "".join(result)


def _finding(rule, relative, line, text, allowed):
    return {"rule": rule, "path": relative, "line": line,
            "text": text.strip()[:200], "_allowed": allowed}


def _python_catches(relative, text, lines):
    findings = []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        tree = None
    if tree is not None:
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                start = node.lineno
                end = getattr(node.body[0], "end_lineno", None) or start
                snippet = lines[start - 1] if 0 < start <= len(lines) else ""
                findings.append(_finding("empty-catch", relative, start, snippet,
                                          _allowed_for(lines, start, end)))
        return findings
    for number, line in enumerate(lines, 1):
        if EXCEPT_PASS_RE.match(line):
            findings.append(_finding("empty-catch", relative, number, line,
                                      _allowed_for(lines, number, number)))
        elif EXCEPT_OPEN_RE.match(line) and number < len(lines) \
                and PASS_LINE_RE.match(lines[number]):
            findings.append(_finding("empty-catch", relative, number, line,
                                      _allowed_for(lines, number, number + 1)))
    return findings


def iter_code_files(root):
    root = Path(root)
    if is_git_root(root):
        proc = _git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z",
                    check=True)
        pairs = []
        seen = set()
        for name in proc.stdout.split("\0"):
            if not name or name in seen:
                continue
            seen.add(name)
            path = root / name
            if _is_reparse(path) or not path.is_file():
                continue
            if path.suffix.lower() in CODE_EXTS:
                pairs.append((Path(name).as_posix(), path))
        return sorted(pairs)
    pairs = []
    for current, dirs, names in os.walk(root, followlinks=False):
        base = Path(current)
        dirs[:] = [name for name in sorted(dirs)
                    if name not in SKIP_DIRS and not _is_reparse(base / name)]
        for name in sorted(names):
            path = base / name
            if _is_reparse(path) or not path.is_file():
                continue
            if path.suffix.lower() in CODE_EXTS:
                pairs.append((path.relative_to(root).as_posix(), path))
    return sorted(pairs)


def scan(root, base):
    root = Path(root)
    findings = []
    files = iter_code_files(root)
    for relative, path in files:
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as exc:
            raise OSError(f"cannot read {relative}: {exc}") from exc
        lines = text.splitlines()
        suffix = path.suffix.lower()
        masked = None
        if suffix in CATCH_EXTS:
            masked = _mask_powershell(text) if suffix in PS_EXTS else _mask_js(text)
            for match in CATCH_RE.finditer(masked):
                start = masked.count("\n", 0, match.start()) + 1
                end = masked.count("\n", 0, match.end()) + 1
                snippet = lines[start - 1] if 0 < start <= len(lines) else ""
                findings.append(_finding("empty-catch", relative, start, snippet,
                                          _allowed_for(lines, start, end)))
        elif suffix == ".py":
            findings.extend(_python_catches(relative, text, lines))
        if suffix in TS_EXTS:
            if masked is None:
                masked = _mask_js(text)
            for number, line in enumerate(masked.splitlines(), 1):
                if AS_UNKNOWN_RE.search(line):
                    snippet = lines[number - 1] if number <= len(lines) else ""
                    findings.append(_finding("as-unknown", relative, number, snippet,
                                              _allowed_for(lines, number, number)))
    if base is not None:
        if slop_gate is None:
            raise ValueError(f"slop_gate.py is required for git diff scanning: {_SLOP_IMPORT_ERROR}")
        for path, number, content in slop_gate.added_lines(base, root):
            if Path(path).suffix.lower() not in TODO_EXTS:
                continue
            if TODO_RE.search(content):
                findings.append(_finding("todo-in-new-code", Path(path).as_posix(),
                                          number, content, _allowed_rules(content)))
    else:
        for relative, path in files:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
            lines = text.splitlines()
            for number, content in enumerate(lines, 1):
                if TODO_RE.search(content):
                    findings.append(_finding("todo-in-new-code", relative, number, content,
                                              _allowed_for(lines, number, number)))
    unique = {}
    for finding in findings:
        key = (finding["rule"], finding["path"], finding["line"])
        if key not in unique:
            unique[key] = finding
    return len(files), [unique[key] for key in sorted(unique, key=lambda k: (k[1], k[2], k[0]))]


def finding_key(finding):
    return f"{finding['rule']}:{finding['path']}:{finding['line']}"


def path_key(finding):
    return f"{finding['rule']}:{finding['path']}"


def load_baseline(path, required=False):
    path = Path(path)
    if not path.exists():
        if required:
            raise ValueError(f"baseline not found: {path}")
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read baseline {path}: {exc}") from exc
    if isinstance(data, dict):
        entries = data.get("entries")
        if not isinstance(entries, list):
            raise ValueError("baseline object must contain an 'entries' list")
    elif isinstance(data, list):
        entries = data
    else:
        raise ValueError("baseline must be a JSON list or an object with 'entries'")
    if not all(isinstance(item, str) and item.strip() for item in entries):
        raise ValueError("baseline entries must be non-empty strings")
    return {item.strip() for item in entries}


def write_baseline(path, keys):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "note": "Reviewed style-gate baseline. Update only after review: "
                "python tools/style_gate.py --update-baseline",
        "entries": sorted(keys),
    }
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(
        (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    temporary.replace(path)


def load_waivers(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read waivers {path}: {exc}") from exc
    if not isinstance(data, list) or not all(isinstance(item, str) and item.strip() for item in data):
        raise ValueError("waivers must be a JSON list of non-empty strings")
    return {item.strip() for item in data}


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default=None, help="git base commit (default: HEAD)")
    parser.add_argument("--baseline", default=None,
                        help="baseline JSON (default: tools/style-baseline.json)")
    parser.add_argument("--waivers", default=None,
                        help="JSON list of RULE:path or RULE:path:line waivers")
    parser.add_argument("--root", default=None,
                        help="repository root (default: git top-level or current directory)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--update-baseline", action="store_true",
                        help="rewrite the baseline after manual review")
    args = parser.parse_args(argv)
    try:
        root = resolve_root(args.root)
        git_mode = is_git_root(root)
        base = None
        if not git_mode:
            if args.base not in (None, "HEAD"):
                raise ValueError("--base requires a git repository")
        else:
            base_ref = args.base or "HEAD"
            proc = _git(root, "rev-parse", "--verify", base_ref + "^{commit}")
            if proc.returncode != 0:
                raise ValueError(f"invalid base commit: {base_ref}")
            base = proc.stdout.strip()
        baseline_path = (_resolve_path(args.baseline, root) if args.baseline
                          else root / DEFAULT_BASELINE)
        baseline = load_baseline(
            baseline_path,
            required=(args.baseline is not None and not args.update_baseline))
        waiver_keys = (load_waivers(_resolve_path(args.waivers, root))
                        if args.waivers else set())
        files_scanned, findings = scan(root, base)
        suppressed = 0
        candidates = []
        for finding in findings:
            if (path_key(finding) in SELF_BASELINE
                    or finding_key(finding) in waiver_keys
                    or path_key(finding) in waiver_keys
                    or finding["rule"].lower() in finding.get("_allowed", set())):
                suppressed += 1
                continue
            candidates.append(finding)
        if args.update_baseline:
            keys = {finding_key(finding) for finding in candidates}
            write_baseline(baseline_path, keys)
            print("WARNING: review (ревью) every baseline entry before committing; "
                  "update only with: python tools/style_gate.py --update-baseline",
                  file=sys.stderr)
            result = {"baseline": _display_path(baseline_path, root),
                      "entries": len(keys), "findings": len(candidates)}
            if args.json:
                print(json.dumps(result, ensure_ascii=False))
            else:
                print(f"style-gate: baseline updated: {len(keys)} entries -> "
                      f"{result['baseline']}")
            return 0
        active = []
        for finding in candidates:
            if finding_key(finding) in baseline or path_key(finding) in baseline:
                suppressed += 1
                continue
            active.append({key: value for key, value in finding.items()
                            if not key.startswith("_")})
        result = {
            "base": base,
            "baseline": _display_path(baseline_path, root),
            "baseline_entries": len(baseline),
            "scanned_files": files_scanned,
            "suppressed": suppressed,
            "findings": active,
        }
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            for finding in active:
                print(f"{finding['path']}:{finding['line']}: {finding['rule']}: "
                      f"{finding['text']}")
            print(f"style-gate: файлов {files_scanned}, находок {len(active)}, "
                  f"подавлено {suppressed}")
        return 1 if active else 0
    except (OSError, ValueError, TypeError, KeyError, subprocess.CalledProcessError) as error:
        print(f"gate error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
