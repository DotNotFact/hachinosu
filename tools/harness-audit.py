"""Static audit of Hachinosu harness instructions.

Flags conflicting/over-broad instructions, forced reviewers or delegation,
generic personas, and amplifier words that are not backed by a hook or gate.
It does not edit files and never calls a model.

CLI:
  python tools\\harness-audit.py [paths...] [--root DIR] [--json] [--strict]
Exit codes: 0 clean, 1 findings, 2 input error.
Suppress one line with `harness-audit: allow <rule> - <reason>`.
"""
import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PATTERNS = (
    "AGENTS.md",
    "CLAUDE.md",
    "rules/**/*.md",
    "skills/*/SKILL.md",
    "templates/starter/AGENTS.md",
    "templates/public/AGENTS.md",
)
RULES = (
    ("conflict-always-never", "HIGH",
     re.compile(r"\b(?:всегда|always)\b[^.;\n]{0,80}\b(?:никогда|never)\b|"
                r"\b(?:никогда|never)\b[^.;\n]{0,80}\b(?:всегда|always)\b", re.I)),
    ("reviewer-per-call", "HIGH",
     re.compile(r"ревьюер\w*\s+(?:на\s+)?кажд\w+\s+вызов|reviewer\s+(?:for\s+)?(?:every|each)\s+(?:tool\s+)?call",
                re.I)),
    ("forced-delegation", "HIGH",
     re.compile(r"обязательно\s+(?:делегируй|передавай|запускай\s+субагент)|"
                r"(?:always|must)\s+delegate\s+to", re.I)),
    ("persona", "MED",
     re.compile(r"^\s*(?:ты\s+(?:сеньор|старший|эксперт|лучший|ведущий)|"
                r"you\s+are\s+(?:a\s+|an\s+)?(?:senior|expert|world-class))", re.I)),
    ("amplifier-caps", "MED",
     re.compile(r"\b(?:IMPORTANT|MUST|CRITICAL)\b|ОЧЕНЬ\s+ВАЖНО|КРИТИЧНО")),
)
GATE_WORDS = re.compile(r"хук|hook|гейт|gate|deny|запрет|тест|test|проверк|verify", re.I)
ALLOW = re.compile(r"harness-audit:\s*allow\s+([\w-]+)", re.I)


def scanned_files(root, paths=None):
    root = Path(root)
    if not root.is_dir():
        raise ValueError(f"root not found: {root}")
    root = root.resolve()
    if paths:
        files = []
        for item in paths:
            path = Path(item)
            if not path.is_absolute():
                path = root / path
            if not path.exists():
                raise ValueError(f"path not found: {item}")
            if path.is_file():
                files.append(path)
            else:
                files.extend(p for p in path.rglob("*.md") if p.is_file())
        return sorted(dict.fromkeys(files))
    files = []
    for pattern in DEFAULT_PATTERNS:
        files.extend(path for path in root.glob(pattern) if path.is_file())
    return sorted(dict.fromkeys(files))


def scan_text(text, path):
    findings = []
    for number, line in enumerate(text.splitlines(), 1):
        allowed = {name.lower() for name in ALLOW.findall(line)}
        for rule, level, pattern in RULES:
            if rule.lower() in allowed or not pattern.search(line):
                continue
            if rule == "amplifier-caps" and (GATE_WORDS.search(line) or line.lstrip().startswith("|")):
                continue
            if (rule == "conflict-always-never"
                    and re.search(r"\b(?:ALWAYS|NEVER)\b", line)
                    and not re.search(r"\b(?:always|never|всегда|никогда)\b", line)):
                continue
            findings.append({
                "file": str(path),
                "line": number,
                "rule": rule,
                "level": level,
                "evidence": line.strip()[:160],
            })
    return findings


def scan(root=ROOT, paths=None):
    files = scanned_files(root, paths)
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        findings.extend(scan_text(text, path))
    return {"files": len(files), "findings": findings,
            "high": sum(1 for f in findings if f["level"] == "HIGH"),
            "med": sum(1 for f in findings if f["level"] == "MED")}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="*")
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true", help="MED also fails")
    args = parser.parse_args(argv)
    try:
        result = scan(args.root, args.paths)
    except (OSError, ValueError) as exc:
        print(f"harness-audit: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        for finding in result["findings"]:
            print(f"{finding['file']}:{finding['line']}: {finding['level']}: "
                  f"{finding['rule']}: {finding['evidence']}")
        print(f"harness-audit: файлов {result['files']}, HIGH {result['high']}, MED {result['med']}")
    if result["high"] or (args.strict and result["med"]):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
