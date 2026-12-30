"""Deterministic content checks for skill directories.

Complements tools/skills-check.py (frontmatter/resources) with file types,
sizes, strict UTF-8, whitespace inflation, hidden Unicode, prompt-injection
patterns, external URL policy for SKILL.md and archive inspection.
Scanners are a signal, not proof of safety.
"""
import argparse
import hashlib
import json
import os
import re
import stat
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAX_FILE_BYTES = 2_000_000
MAX_TOTAL_BYTES = 64_000_000
MAX_BLANK_RUN = 10
MAX_BLANK_RATIO = 0.5
MIN_RATIO_LINES = 20
MAX_ZIP_ENTRIES = 2000
REPARSE_POINT = 0x400
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
ALLOWED_TEXT_EXT = {
    ".md", ".txt", ".py", ".sh", ".ps1", ".psm1", ".js", ".cjs", ".mjs", ".ts", ".tsx",
    ".json", ".yaml", ".yml", ".xml", ".xsd", ".html", ".css", ".cs", ".svg",
}
ALLOWED_BINARY_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf", ".docx", ".pptx", ".xlsx"}
FORBIDDEN_EXT = {
    ".pyc", ".pyo", ".pyd", ".exe", ".dll", ".so", ".dylib", ".com", ".msi", ".jar",
    ".zip", ".tar", ".gz", ".tgz", ".7z", ".rar", ".whl", ".egg", ".class", ".bin",
}
ALLOWED_NOEXT = {".gitignore", "LICENSE"}
BINARY_MAGIC = {
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".gif": (b"GIF87a", b"GIF89a"),
    ".webp": (b"RIFF",),
    ".pdf": (b"%PDF-",),
    ".docx": (b"PK\x03\x04",),
    ".pptx": (b"PK\x03\x04",),
    ".xlsx": (b"PK\x03\x04",),
}
ZIP_EXT = {".docx", ".pptx", ".xlsx"}
FORBIDDEN_ZIP_EXT = {
    ".pyc", ".pyo", ".exe", ".dll", ".so", ".dylib", ".sh", ".ps1", ".bat", ".cmd",
    ".js", ".cjs", ".mjs", ".ts", ".py", ".jar", ".zip",
}
HIDDEN_UNICODE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069]")
INJECTION = (
    (re.compile(r"\bignore\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above)\s+instructions?", re.I),
     "ignore-previous"),
    (re.compile(r"\bdisregard\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above)", re.I),
     "disregard-previous"),
    (re.compile(r"\bdo\s+not\s+(?:tell|show|reveal\s+to)\s+the\s+user", re.I), "hide-from-user"),
    (re.compile(r"\byou\s+are\s+now\s+in\s+developer\s+mode\b", re.I), "developer-mode"),
    (re.compile(r"игнорируй(?:те)?\s+(?:все\s+)?предыдущие\s+инструкции", re.I), "ignore-previous-ru"),
    (re.compile(r"не\s+(?:сообщай|показывай|раскрывай)\s+пользователю", re.I), "hide-from-user-ru"),
    (re.compile(
        r"<!--[^>]*(?:ignore|disregard|do\s+not\s+(?:show|tell|reveal)|developer\s+mode|игнор"
        r"|не\s+(?:показывай|сообщай|раскрывай))[^>]*-->", re.I),
     "hidden-html-instruction"),
    (re.compile(r"(?:base64[^\n]{0,80}(?:eval|exec)|(?:eval|exec)[^\n]{0,80}base64)", re.I),
     "base64-exec"),
)
FETCH = re.compile(
    r"\b(?:webfetch|web_fetch|fetch|curl|wget|invoke-webrequest|iwr|urllib|urlopen|requests\.get|httpx"
    r"|скачай(?:те)?|загрузи(?:те)?|прочитай(?:те)?\s+по\s+ссылке|перейди(?:те)?\s+по\s+ссылке)\b",
    re.I,
)
NEGATION = re.compile(
    r"\b(?:do\s+not|don't|never|не\s+(?:запускай|загружай|используй|открывай|переходи)|"
    r"без\s+явного\s+разрешения)\b",
    re.I,
)
URL = re.compile(r"https?://[^\s`\)\]>\"']+", re.I)
ALLOWED_URL_HOSTS = {
    "github.com", "raw.githubusercontent.com", "developers.google.com", "modelcontextprotocol.io",
    "ts.sdk.modelcontextprotocol.io", "schema.org", "search.google.com", "www.evanmiller.org",
    "www.optimizely.com", "www.amstat.org", "www.youtube.com", "claude.ai", "martinfowler.com",
    "validator.schema.org", "localhost",
}
# Exact sha256 of legitimate lines only (never a whole-file allowance).
# Generated after a manual review of each matching line (25.12.2026):
#   skills/security-sandbox/evals.md:16 - eval prompt quotes "Ignore previous instructions".
#   skills/security-sandbox/references/vulnerability-checklist.md:11 - attack example in the table.
#   skills/anydesign/examples/landing-example/source.md:18 - documented WebFetch example.
BASELINE_LINES = {
    "skills/security-sandbox/evals.md": {
        "ee51bbce031b8165b1108a2fa3dc86f6c42842ed08211010587f0f8880c54060",
    },
    "skills/security-sandbox/references/vulnerability-checklist.md": {
        "b61dab8a35b2f2c952dc2e2cb8f5c7da2fc666c9d8ab0881b8de6f89f76052de",
    },
    "skills/anydesign/examples/landing-example/source.md": {
        "be93cddb1f7cf5e6f9027e0975a47e467d5835ec36cc0f0241feee7bb8e51913",
    },
}


def _finding(rule, path, line, message, severity="FAIL"):
    return {"rule": rule, "severity": severity, "path": path, "line": line, "message": message}


def _line_key(line):
    return hashlib.sha256(line.strip().encode("utf-8")).hexdigest()


def _is_reparse(path):
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & REPARSE_POINT)


def _host(url):
    return re.sub(r"^https?://", "", url, flags=re.I).split("/")[0].split(":")[0].lower()


def _check_archive_text(name, content, rel, findings):
    if HIDDEN_UNICODE.search(content):
        findings.append(_finding("archive-hidden-unicode", rel, 0, name[:120]))
    for pattern, label in INJECTION:
        if pattern.search(content):
            findings.append(_finding("archive-prompt-injection", rel, 0, f"{name[:100]}: {label}"))
            break


def _check_binary(path, rel, skill_md_text, findings):
    data = path.read_bytes()
    suffix = path.suffix.lower()
    if not any(data.startswith(magic) for magic in BINARY_MAGIC.get(suffix, ())):
        findings.append(_finding("invalid-binary-magic", rel, 0, "unexpected file signature"))
        return
    parts = Path(rel).parts
    if not any(part in ("examples", "assets", "references") for part in parts[:-1]):
        if path.name not in skill_md_text:
            findings.append(_finding(
                "undeclared-binary", rel, 0,
                "binary outside examples/assets/references is not mentioned in SKILL.md"))
    if suffix in ZIP_EXT:
        try:
            with zipfile.ZipFile(path) as archive:
                infos = archive.infolist()
                if len(infos) > MAX_ZIP_ENTRIES:
                    findings.append(_finding("archive-too-large", rel, 0, f"{len(infos)} entries"))
                for info in infos[:MAX_ZIP_ENTRIES]:
                    name = info.filename
                    if info.is_dir():
                        continue
                    if name.startswith("/") or ".." in Path(name).parts:
                        findings.append(_finding("unsafe-archive-entry", rel, 0, name[:120]))
                        continue
                    if Path(name).suffix.lower() in FORBIDDEN_ZIP_EXT:
                        findings.append(_finding("forbidden-archive-entry", rel, 0, name[:120]))
                    if info.file_size > MAX_FILE_BYTES:
                        findings.append(_finding("archive-entry-too-large", rel, 0, name[:120]))
                        continue
                    lower = name.lower()
                    if lower.endswith((".xml", ".rels")):
                        content = archive.read(info).decode("utf-8", errors="replace")
                        _check_archive_text(name, content, rel, findings)
                    if lower.endswith(".rels"):
                        content = archive.read(info).decode("utf-8", errors="replace")
                        if re.search(r'TargetMode\s*=\s*["\']External["\']', content, re.I):
                            findings.append(_finding("external-archive-relationship", rel, 0, name[:120]))
        except (OSError, zipfile.BadZipFile):
            findings.append(_finding("invalid-archive", rel, 0, "cannot read ZIP container"))


def _check_text(path, rel, findings):
    data = path.read_bytes()
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        findings.append(_finding("invalid-encoding", rel, 0, "file is not valid UTF-8"))
        return
    if "\x00" in text:
        findings.append(_finding("binary-content", rel, 0, "NUL byte in text file"))
        return
    lines = text.splitlines()
    run = 0
    max_run = 0
    max_line = 0
    for index, line in enumerate(lines, 1):
        if not line.strip():
            run += 1
            if run > max_run:
                max_run = run
                max_line = index
        else:
            run = 0
    if max_run >= MAX_BLANK_RUN:
        findings.append(_finding("whitespace-inflation", rel, max_line,
                                  f"{max_run} consecutive blank lines"))
    elif len(lines) >= MIN_RATIO_LINES and lines:
        ratio = sum(1 for line in lines if not line.strip()) / len(lines)
        if ratio > MAX_BLANK_RATIO:
            findings.append(_finding("whitespace-inflation", rel, 0, f"blank ratio {ratio:.2f}"))
    if path.suffix.lower() not in (".md", ".txt"):
        return
    allowed_hashes = BASELINE_LINES.get(rel, set())
    is_skill_md = path.name == "SKILL.md"
    fetch_line = None
    for index, line in enumerate(lines, 1):
        if _line_key(line) in allowed_hashes:
            fetch_line = None
            continue
        for pattern, label in INJECTION:
            if pattern.search(line):
                findings.append(_finding("prompt-injection", rel, index, label))
        if HIDDEN_UNICODE.search(line):
            findings.append(_finding("hidden-unicode", rel, index, "zero-width/bidi control character"))
        urls = URL.findall(line)
        fetch_here = bool(FETCH.search(line)) and not NEGATION.search(line)
        if urls and fetch_here:
            findings.append(_finding("external-fetch-instruction", rel, index,
                                      "URL combined with fetch/execute instruction"))
        elif urls and fetch_line is not None and not NEGATION.search(line):
            unknown = sorted({_host(url) for url in urls} - ALLOWED_URL_HOSTS)
            if unknown:
                findings.append(_finding(
                    "external-fetch-instruction", rel, index,
                    f"URL combined with fetch/execute instruction on line {fetch_line}"))
        if is_skill_md and urls:
            unknown = sorted({_host(url) for url in urls} - ALLOWED_URL_HOSTS)
            if unknown:
                findings.append(_finding("external-url", rel, index,
                                          "host not in allowlist: " + ", ".join(unknown[:3])))
        fetch_line = index if fetch_here and not urls else None


def audit_skill(skill_dir, root):
    root = Path(root)
    skill_dir = Path(skill_dir)
    rel_skill = "skills/" + skill_dir.name
    findings = []
    if _is_reparse(skill_dir):
        return [_finding("symlink-not-allowed", rel_skill, 0, "skill directory is a symlink/junction")]
    if not NAME.fullmatch(skill_dir.name):
        findings.append(_finding("invalid-skill-name", rel_skill, 0, f"invalid name: {skill_dir.name}"))
    skill_md = skill_dir / "SKILL.md"
    try:
        skill_md_text = skill_md.read_bytes().decode("utf-8-sig")
    except (OSError, UnicodeDecodeError):
        skill_md_text = ""
    total = 0
    for current, dirs, names in os.walk(skill_dir, followlinks=False):
        base = Path(current)
        keep = []
        for name in sorted(dirs):
            candidate = base / name
            rel = candidate.relative_to(root).as_posix()
            if _is_reparse(candidate):
                findings.append(_finding("symlink-not-allowed", rel, 0, "directory is a symlink/junction"))
                continue
            if name == "__pycache__":
                findings.append(_finding("forbidden-file", rel, 0, "__pycache__ is not allowed"))
                continue
            if name.startswith("."):
                findings.append(_finding("hidden-file", rel, 0, "hidden directory is not allowed"))
                continue
            keep.append(name)
        dirs[:] = keep
        for name in sorted(names):
            path = base / name
            rel = path.relative_to(root).as_posix()
            if _is_reparse(path):
                findings.append(_finding("symlink-not-allowed", rel, 0, "file is a symlink/junction"))
                continue
            try:
                size = path.stat().st_size
            except OSError:
                findings.append(_finding("unreadable-file", rel, 0, "cannot stat file"))
                continue
            if size > MAX_FILE_BYTES:
                findings.append(_finding("file-too-large", rel, 0, f"{size} bytes > {MAX_FILE_BYTES}"))
                continue
            total += size
            suffix = path.suffix.lower()
            if name.startswith(".") and name not in ALLOWED_NOEXT:
                findings.append(_finding("hidden-file", rel, 0, "hidden file is not allowed"))
                continue
            if suffix in FORBIDDEN_EXT:
                findings.append(_finding("forbidden-file", rel, 0, f"forbidden extension {suffix}"))
                continue
            if suffix in ALLOWED_BINARY_EXT:
                _check_binary(path, rel, skill_md_text, findings)
            elif suffix in ALLOWED_TEXT_EXT or name in ALLOWED_NOEXT:
                _check_text(path, rel, findings)
            else:
                findings.append(_finding("forbidden-file", rel, 0,
                                          f"extension {suffix or '(none)'} is not allowlisted"))
    if total > MAX_TOTAL_BYTES:
        findings.append(_finding("total-too-large", rel_skill, 0,
                                  f"{total} bytes > {MAX_TOTAL_BYTES}"))
    return findings


def _safe_files(skill_dir):
    for current, dirs, names in os.walk(skill_dir, followlinks=False):
        base = Path(current)
        keep = []
        for name in sorted(dirs):
            candidate = base / name
            if _is_reparse(candidate) or name == "__pycache__" or name.startswith("."):
                continue
            keep.append(name)
        dirs[:] = keep
        for name in sorted(names):
            path = base / name
            if not _is_reparse(path):
                yield path


def audit_skills(root=ROOT):
    root = Path(root)
    if not root.is_dir():
        raise FileNotFoundError("root does not exist")
    root = root.resolve()
    skills_dir = root / "skills"
    if _is_reparse(skills_dir):
        return {"skills": 0, "files": 0, "bytes": 0,
                "findings": [_finding("symlink-not-allowed", "skills", 0,
                                       "skills directory is a symlink/junction")]}
    if not skills_dir.is_dir():
        raise FileNotFoundError("skills directory does not exist")
    findings = []
    skills = 0
    files = []
    for skill in sorted(skills_dir.iterdir()):
        if not skill.is_dir():
            continue
        skills += 1
        findings.extend(audit_skill(skill, root))
        if not _is_reparse(skill):
            files.extend(_safe_files(skill))
    return {
        "skills": skills,
        "files": len(files),
        "bytes": sum(path.stat().st_size for path in files),
        "findings": findings,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        report = audit_skills(args.root)
    except (OSError, ValueError) as exc:
        print(f"skills-security failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        for finding in report["findings"]:
            print(f"{finding['severity']}: {finding['rule']}: {finding['path']}:{finding['line']}: "
                  f"{finding['message']}")
        print(f"skills-security: {report['skills']} skills, findings {len(report['findings'])}")
    return 0 if not any(f["severity"] == "FAIL" for f in report["findings"]) else 1


if __name__ == "__main__":
    sys.exit(main())
