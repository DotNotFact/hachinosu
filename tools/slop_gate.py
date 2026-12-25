#!/usr/bin/env python3
"""Checks added lines for stubs, elisions, disabled tests and deleted tests.

Usage: python slop_gate.py <base_commit> [waivers.json]
waivers.json: ["RULE:path", ...]; keep it outside the agent's write area.
Exit: 0 pass, 1 findings, 2 gate/input error.
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path


def _git_env():
    blocked = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX",
               "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"}
    return {key: value for key, value in os.environ.items() if key.upper() not in blocked}

CODE = {".py", ".ps1", ".ts", ".tsx", ".js", ".jsx", ".rs", ".cs"}
TEST_PATH = re.compile(r"(^|/)(tests?|evals)/|\.(test|spec)\.|_test\.")
RULES = {
    "STUB": r"\b(TODO|FIXME|XXX)\b|NotImplemented(Error|Exception)|\b(todo|unimplemented)!\(",
    "ELISION": r"(?i)(#|//|/\*|<!--)\s*(\.\.\.|…|rest of (the )?(code|file)|existing code|остальн)",
    "EMPTY": r"^\s*(pass|\.\.\.)\s*$|except[^:]*:\s*pass\b|catch\s*(\([^)]*\))?\s*\{\s*\}",
    "TEST_OFF": r"(mark\.|unittest\.)(skip|xfail)\b|\.(skip|only)\(|#\[ignore|\[Ignore|assert\s+True\b|expect\(true\)",
    "SUPPRESS": r"#\s*(noqa|type:\s*ignore)|@ts-(ignore|nocheck)|eslint-disable|#!?\[allow\(",
}
# Built-in baseline: detector tables and their rule fixtures (slop_gate + style_gate).
SELF_BASELINE = frozenset({
    "STUB:tools/slop_gate.py",
    "TEST_OFF:tools/slop_gate.py",
    "SUPPRESS:tools/slop_gate.py",
    "STUB:tests/test_slop_gate.py",
    "ELISION:tests/test_slop_gate.py",
    "TEST_OFF:tests/test_slop_gate.py",
    "SUPPRESS:tests/test_slop_gate.py",
    "STUB:tools/style_gate.py",
    "EMPTY:tools/style_gate.py",
    "STUB:tests/test_style_gate.py",
    "EMPTY:tests/test_style_gate.py",
})


def repo_root():
    done = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True, encoding="utf-8", errors="replace", check=True, env=_git_env(),
    )
    root = done.stdout.strip()
    if not root:
        raise ValueError("not a git repository")
    return Path(root)


def git(root, *args):
    done = subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotepath=false", *args],
        capture_output=True, encoding="utf-8", errors="replace", check=True, env=_git_env(),
    )
    return done.stdout


def added_lines(base, root=None):
    root = repo_root() if root is None else Path(root)
    path, number, in_hunk = None, 0, False
    diff = git(root, "diff", "--unified=0", "--no-color", "--no-ext-diff",
               "--src-prefix=a/", "--dst-prefix=b/", base, "--")
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            path, in_hunk = None, False
        elif not in_hunk and line.startswith("+++ b/"):
            path = line[6:].rstrip("\t")
        elif line.startswith("@@"):
            number = int(re.search(r"\+(\d+)", line).group(1))
            in_hunk = True
        elif in_hunk and path and line.startswith("+"):
            yield path, number, line[1:]
            number += 1
    for name in git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0"):
        if name and Path(name).suffix.lower() in CODE:
            text = (root / name).read_text(encoding="utf-8-sig", errors="replace")
            for index, content in enumerate(text.splitlines(), 1):
                yield name, index, content


def load_waivers(path):
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
        raise ValueError("waivers must be a JSON list of strings")
    return set(data)


def main(argv):
    if len(argv) not in (2, 3):
        print("usage: slop_gate.py <base> [waivers.json]", file=sys.stderr)
        return 2
    try:
        root = repo_root()
        waived = set(SELF_BASELINE)
        if len(argv) == 3:
            waived |= load_waivers(argv[2])
        base = git(root, "rev-parse", "--verify", argv[1] + "^{commit}").strip()
        findings = []
        for path, number, text in added_lines(base, root):
            if Path(path).suffix.lower() not in CODE:
                continue
            for rule, pattern in RULES.items():
                if re.search(pattern, text) and f"{rule}:{path}" not in waived:
                    findings.append({"rule": rule, "path": path, "line": number})
        removed = git(root, "diff", "--name-only", "--no-renames", "--diff-filter=D", base, "--")
        for path in removed.splitlines():
            if TEST_PATH.search(path) and f"TEST_DELETED:{path}" not in waived:
                findings.append({"rule": "TEST_DELETED", "path": path, "line": 0})
    except (OSError, ValueError, TypeError, subprocess.CalledProcessError) as error:
        print(f"gate error: {error}", file=sys.stderr)
        return 2
    print(json.dumps({"base": base, "findings": findings}, ensure_ascii=False))
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
