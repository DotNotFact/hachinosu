"""Verify templates/public/manifest.sha256 against files on disk.

Used by hooks/verify.ps1 in an exported public kit where the source-only
scripts/export-kit.py and scripts/re-pin.py are absent. In the source
checkout hooks/verify.ps1 runs scripts/re-pin.py --check instead.

CLI: python tools\\manifest-check.py [--root DIR] [--manifest PATH]
Exit: 0 all pinned files match, 1 mismatch/missing, 2 input error.
"""
import argparse
import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST = Path("templates/public/manifest.sha256")


def matches(contents, expected):
    if hashlib.sha256(contents).hexdigest() == expected:
        return True
    if b"\r\n" not in contents:
        return False
    try:
        text = contents.decode("utf-8")
    except UnicodeDecodeError:
        return False
    # Export pins UTF-8 text with LF. Git can materialize it with Windows CRLF.
    normalized = text.replace("\r\n", "\n").encode("utf-8")
    return hashlib.sha256(normalized).hexdigest() == expected


def check(root, manifest):
    root = Path(root)
    manifest = Path(manifest)
    if not root.is_dir():
        raise FileNotFoundError(f"root not found: {root}")
    if not manifest.is_file():
        raise FileNotFoundError(f"manifest not found: {manifest}")
    problems = []
    count = 0
    for number, line in enumerate(manifest.read_text(encoding="ascii").splitlines(), 1):
        if not line.strip():
            continue
        if "  " not in line:
            raise ValueError(f"invalid manifest line {number}")
        digest, name = line.split("  ", 1)
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest) or not name:
            raise ValueError(f"invalid manifest line {number}")
        path = root / name
        if not path.is_file():
            problems.append(f"missing: {name}")
            continue
        if path.is_symlink():
            problems.append(f"symlink: {name}")
            continue
        if not matches(path.read_bytes(), digest):
            problems.append(f"hash mismatch: {name}")
        count += 1
    return count, problems


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--manifest", default=None)
    args = parser.parse_args(argv)
    root = Path(args.root)
    manifest = Path(args.manifest) if args.manifest else root / DEFAULT_MANIFEST
    try:
        count, problems = check(root, manifest)
    except (OSError, ValueError) as exc:
        print(f"manifest-check failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    for problem in problems:
        print(f"FAIL: {problem}")
    print(f"manifest-check: files {count}, problems {len(problems)}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
