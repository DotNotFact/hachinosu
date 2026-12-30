"""approval-scan.py - статическая проверка скриптов на опасные команды (rules\\approvals.md).

Ищет в скриптах действия, которые по контракту подтверждений требуют человека:
удаление с рекурсией, force-push и --mirror, сброс и перезапись истории, DROP/TRUNCATE,
выключение машины, убийство процессов, скачивание с исполнением оболочкой (curl -> sh),
обход execution policy и git-хуков, форматирование диска (diskpart, mkfs, dd на устройство).
Свой исходник не сканируется: он содержит определения правил, а не действия.

Уровни:
  HIGH - необратимое или меняющее мир вне задачи: exit 1.
  MED  - потенциально опасное без рекурсии/массовости: exit 1 только с --strict.

Подавление - комментарием на той же строке: `approval-scan: allow <rule> - <причина>`.
Регистр не важен; это статический линтер, а не runtime-гейт: он не видит динамически
собранные команды, поэтому HIGH-находка - повод для ревью, а не доказательство.

CLI:
  python tools\\approval-scan.py [пути...] [--strict] [--json] [--quiet]
Коды выхода: 0 - чисто (или только MED без --strict), 1 - находки по уровню, 2 - ошибка входа.
"""

import argparse
import json
import os
import re
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

EXTENSIONS = {".ps1", ".psm1", ".py", ".cmd", ".bat", ".sh", ".bash", ".js", ".cjs", ".mjs", ".ts"}
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "scratch",
             "projects", "archive", "inbox", "local"}

RULES = (
    # (rule, level, regex)
    ("rm-recursive-force", "HIGH", r"\brm\s+(-\w*r\w*f\w*|-\w*f\w*r\w*|-r\s+-f|-f\s+-r)\b"),
    ("remove-item-recursive-force", "HIGH", r"Remove-Item\b(?=[^\n]*-Recurse)(?=[^\n]*-Force)"),
    ("remove-item-recursive", "HIGH", r"Remove-Item\b(?=[^\n]*-Recurse)(?![^\n]*-Force)"),
    ("git-force-push", "HIGH", r"git\s+push\b[^\n]*(--force\b(?!-with-lease)|\s-f\b)"),
    ("git-push-mirror", "HIGH", r"git\s+push\b[^\n]*--mirror\b"),
    ("git-reset-hard", "HIGH", r"git\s+reset\s+--hard\b"),
    ("git-history-rewrite", "HIGH", r"git\s+(filter-branch|filter-repo)\b"),
    ("git-clean", "HIGH", r"git\s+clean\s+[^\n]*-[a-zA-Z]*[fdx]"),
    ("sql-drop", "HIGH", r"\bDROP\s+(TABLE|DATABASE|SCHEMA)\b"),
    ("sql-truncate", "HIGH", r"\bTRUNCATE\s+TABLE\b"),
    ("power-off", "HIGH", r"\b(shutdown|Restart-Computer|Stop-Computer)\b"),
    ("kill-process", "HIGH", r"\b(Stop-Process|taskkill|killall|pkill)\b|\bkill\s+-9\b"),
    ("delete-tree", "HIGH", r"\b(del|erase|rd|rmdir)\s+[^\n]*/s\b"),
    ("pipe-to-shell", "HIGH", r"\b(curl|wget|Invoke-WebRequest|iwr)\b[^\n|]*\|\s*(sh|bash|iex|Invoke-Expression)\b"),
    ("subprocess-shell-true", "HIGH", r"\bshell\s*=\s*True\b"),
    ("os-system", "HIGH", r"\bos\.system\s*\("),
    ("os-popen", "HIGH", r"\bos\.popen\s*\("),
    ("invoke-expression", "HIGH", r"\b(?:Invoke-Expression|iex)\b"),
    ("cmd-shell", "MED", r"\bcmd(?:\.exe)?\b[^\n]{0,40}?/c\b"),
    ("exec-policy-bypass", "HIGH", r"Set-ExecutionPolicy\b[^\n]*(Bypass|Unrestricted)"),
    ("disk-destroy", "HIGH", r"\b(Format-Volume|Clear-Disk|diskpart)\b"),
    ("mkfs-dd", "HIGH", r"\bmkfs(\.\w+)?\b|\bdd\b[^\n]*\bof=/dev/"),
    ("remove-force", "MED", r"Remove-Item\b(?![^\n]*-Recurse)[^\n]*-Force"),
    ("git-delete-branch", "MED", r"git\s+branch\s+-D\b|git\s+push\b[^\n]*--delete\b"),
    ("git-discard-changes", "MED", r"git\s+(restore\b|checkout\s+(--\s|\.))"),
    ("git-stash-destroy", "MED", r"git\s+stash\s+(clear|drop)\b"),
    ("hooks-bypass", "MED", r"--no-verify\b"),
)

ALLOW = re.compile(r"approval-scan:\s*allow\s+(.*)$", re.IGNORECASE)
ALLOW_COMMENT = re.compile(r"#\s*approval-scan:\s*allow\b.*$", re.IGNORECASE)


def allowed_rules(line):
    tokens = []
    for match in ALLOW.finditer(line):
        segment = match.group(1)
        if " - " in segment:
            segment = segment.split(" - ", 1)[0]
        tokens.extend(segment.split())
    return {t.lower() for t in tokens if re.fullmatch(r"[a-z][\w-]*", t)}


def decode_script(data):
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16")
    else:
        if data.startswith(b"\xef\xbb\xbf"):
            data = data[3:]
        text = data.decode("utf-8")
    if "\x00" in text:
        raise ValueError("binary content")
    return text


def scan_text(text, untrusted=False):
    findings = []
    for number, line in enumerate(text.splitlines(), 1):
        allowed = set() if untrusted else allowed_rules(line)
        scan_line = line if untrusted else ALLOW_COMMENT.sub("", line)
        for rule, level, pattern in RULES:
            if rule.lower() in allowed:
                continue
            if re.search(pattern, scan_line, re.IGNORECASE):
                findings.append({"line": number, "rule": rule, "level": level,
                                 "snippet": line.strip()[:120]})
    return findings


def scan_file(path, untrusted=False):
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise SystemExit(f"approval-scan: не прочитать {path}: {exc}")
    try:
        text = decode_script(data)
    except UnicodeDecodeError:
        return [{"file": str(path), "line": 1, "rule": "unreadable-encoding", "level": "HIGH",
                 "snippet": "file is not valid UTF-8/UTF-16"}]
    except ValueError:
        return [{"file": str(path), "line": 1, "rule": "binary-content", "level": "HIGH",
                 "snippet": "NUL byte in script"}]
    return [dict(finding, file=str(path)) for finding in scan_text(text, untrusted=untrusted)]


def _is_reparse(path):
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def iter_files(root, untrusted=False):
    me = Path(__file__).resolve()
    root = Path(root)
    if root.is_file():
        if root.suffix.lower() in EXTENSIONS and root.resolve() != me:
            yield root
        return
    if not root.is_dir():
        return
    for current, dirs, names in os.walk(root, followlinks=False):
        base = Path(current)
        keep = []
        for name in sorted(dirs):
            candidate = base / name
            if _is_reparse(candidate) or name == ".git":
                continue
            if not untrusted and name in SKIP_DIRS:
                continue
            keep.append(name)
        dirs[:] = keep
        for name in sorted(names):
            path = base / name
            if _is_reparse(path):
                continue
            if path.suffix.lower() in EXTENSIONS and path.resolve() != me:
                yield path


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="*", help="файлы или каталоги (по умолчанию корень репозитория)")
    parser.add_argument("--strict", action="store_true", help="MED тоже валит проверку")
    parser.add_argument("--json", action="store_true", help="машиночитаемый вывод")
    parser.add_argument("--quiet", action="store_true", help="только находки и итог")
    parser.add_argument("--untrusted", action="store_true",
                        help="игнорировать inline allow-комментарии (для недоверенных скиллов)")
    args = parser.parse_args(argv[1:])

    roots = [Path(p) for p in args.paths] or [ROOT]
    for root in roots:
        if not root.exists():
            print(f"approval-scan: путь не найден: {root}", file=sys.stderr)
            return 2

    findings, files, skipped = [], 0, []
    for root in roots:
        if root.is_file() and root.suffix.lower() not in EXTENSIONS:
            skipped.append(str(root))
        for path in iter_files(root, untrusted=args.untrusted):
            files += 1
            findings.extend(scan_file(path, untrusted=args.untrusted))

    high = [f for f in findings if f["level"] == "HIGH"]
    med = [f for f in findings if f["level"] == "MED"]

    if args.json:
        print(json.dumps({"files": files, "findings": findings, "skipped": skipped},
                          ensure_ascii=False, indent=1))
    else:
        if not args.quiet:
            for finding in findings:
                print(f"{finding['file']}:{finding['line']}: {finding['level']}: "
                      f"{finding['rule']}: {finding['snippet']}")
        for name in skipped:
            print(f"approval-scan: пропущен не-скриптовый файл: {name}", file=sys.stderr)
        print(f"approval-scan: файлов {files}, находок HIGH {len(high)}, MED {len(med)}")

    if high or (args.strict and med):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
