"""Read-only discovery adapters for loop tasks (T13 / #87).

Collects problem events from failed test output (unittest/pytest), JUnit XML,
local CI logs and GitHub issue JSON into a deduplicated JSONL queue at
state\\tasks\\perpetual\\discovered.jsonl with status "needs_review".
No model calls are made and input files are never modified.

CLI:
  python tools\\discovery.py collect --root DIR [--input FILE ...]
      [--issues-file FILE ...] [--gh-repo OWNER/REPO] [--output PATH] [--json]
Exit: 0 collected (including new=0), 1 refused (no input sources),
      2 input/usage error.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = Path("state/tasks/perpetual/discovered.jsonl")
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
UNITTEST_RE = re.compile(r"^(FAIL|ERROR):\s+(\S+)(?:\s+\(([^()]+)\))?\s*$")
PYTEST_RE = re.compile(r"^(FAILED|ERROR)\s+(\S+)(?:\s+-\s+(.*))?$")
CI_PREFIX_RE = re.compile(r"^(FAIL:|FAILED\b|ERROR:)")
EXIT_CODE_RE = re.compile(
    r"(?i)\b(?:exit(?:ed)?(?:\s+with)?\s+code|exit\s+status)\s*[:=]?\s*(-?\d+)\b")
MAX_TITLE = 200
MAX_DETAIL = 1000
EVENT_KEYS = ("id", "source", "kind", "title", "detail", "status", "discovered_at")


class NoSourcesError(ValueError):
    """Refusal when no discovery source was given (CLI exit 1)."""


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _one_line(value):
    return " ".join(str(value).split())


def event_id(source, line, text):
    raw = f"{source}:{line}:{text}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _event(source, kind, title, detail, line, text, discovered_at):
    return {
        "id": event_id(source, line, text),
        "source": source,
        "kind": kind,
        "title": _one_line(title)[:MAX_TITLE],
        "detail": _one_line(detail)[:MAX_DETAIL],
        "status": "needs_review",
        "discovered_at": discovered_at or now_iso(),
    }


def _unittest_match(line):
    match = UNITTEST_RE.match(line)
    if not match:
        return None
    label, name, location = match.groups()
    if location is None and not name.startswith("test_"):
        return None
    return label, name, location or ""


def _pytest_match(line):
    match = PYTEST_RE.match(line)
    if not match:
        return None
    label, nodeid, reason = match.groups()
    if "::" not in nodeid and not nodeid.endswith(".py"):
        return None
    return label, nodeid, reason or ""


def _iter_text_events(text):
    for number, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        match = _unittest_match(line)
        if match:
            label, name, location = match
            where = f" ({location})" if location else ""
            yield number, line, "unittest", f"unittest {label}: {name}{where}"
            continue
        match = _pytest_match(line)
        if match:
            label, nodeid, _reason = match
            yield number, line, "pytest", f"pytest {label}: {nodeid}"
            continue
        if CI_PREFIX_RE.match(line):
            yield number, line, "ci", f"CI: {line}"
            continue
        match = EXIT_CODE_RE.search(line)
        if match and int(match.group(1)) != 0:
            yield number, line, "ci", f"CI exit code {int(match.group(1))}"


def _parse_text_kinds(text, source, allowed, discovered_at=None):
    events = []
    for number, line, kind, title in _iter_text_events(text):
        if kind in allowed:
            events.append(_event(source, kind, title, line, number, line, discovered_at))
    return events


def parse_unittest(text, source, discovered_at=None):
    return _parse_text_kinds(text, source, {"unittest"}, discovered_at)


def parse_pytest(text, source, discovered_at=None):
    return _parse_text_kinds(text, source, {"pytest"}, discovered_at)


def parse_ci_log(text, source, discovered_at=None):
    return _parse_text_kinds(text, source, {"ci"}, discovered_at)


def parse_log(text, source, discovered_at=None):
    return _parse_text_kinds(text, source, {"unittest", "pytest", "ci"}, discovered_at)


def _local_name(tag):
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def parse_junit(text, source, discovered_at=None):
    try:
        root = ET.fromstring(text.encode("utf-8"))
    except ET.ParseError as exc:
        raise ValueError(f"invalid JUnit XML in {source}: {exc}") from exc
    if _local_name(root.tag) not in ("testsuites", "testsuite"):
        raise ValueError(f"not JUnit XML in {source}: root <{_local_name(root.tag)}>")
    events = []
    for testcase in root.iter():
        if _local_name(testcase.tag) != "testcase":
            continue
        classname = testcase.get("classname") or ""
        name = testcase.get("name") or ""
        file_name = testcase.get("file") or ""
        label = ".".join(part for part in (classname, name) if part) or "testcase"
        for child in list(testcase):
            tag = _local_name(child.tag)
            if tag not in ("failure", "error"):
                continue
            ftype = child.get("type") or ""
            message = child.get("message") or ""
            body = _one_line(child.text or "")[:300]
            parts = [part for part in (ftype, message, body) if part]
            detail = f"{tag}: " + " | ".join(parts) if parts else tag
            if file_name:
                detail = f"{detail} [{file_name}]"
            text_key = f"{label} [{tag}] {ftype} {message}"
            events.append(_event(source, "junit", f"JUnit {tag}: {label}",
                                  detail, 0, text_key, discovered_at))
    return events


def parse_issues(data, source, discovered_at=None):
    if isinstance(data, dict):
        if "issues" not in data:
            raise ValueError("issues JSON must be a list or an object with an issues list")
        data = data["issues"]
    if not isinstance(data, list):
        raise ValueError("issues JSON must be a list of objects")
    events = []
    for item in data:
        if not isinstance(item, dict):
            raise ValueError("issue entry must be an object")
        if "pull_request" in item:
            continue
        number = item.get("number")
        if isinstance(number, bool) or not isinstance(number, int) or number < 0:
            raise ValueError("issue number must be a non-negative integer")
        title = item.get("title")
        if not isinstance(title, str):
            raise ValueError("issue title must be a string")
        state = str(item.get("state") or "open")
        url = str(item.get("url") or item.get("html_url") or "")
        clean_title = _one_line(title)
        detail = f"state={state} url={url}".strip()
        text_key = f"#{number} {clean_title}"
        events.append(_event(source, "issue", f"issue #{number}: {clean_title}",
                              detail, number, text_key, discovered_at))
    return events


def _classify_and_parse(path, source, text, discovered_at):
    stripped = text.lstrip()
    suffix = path.suffix.lower()
    if suffix == ".xml" or stripped.startswith(("<?xml", "<testsuite", "<testsuites")):
        return parse_junit(text, source, discovered_at)
    if suffix == ".json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON in {source}: {exc}") from exc
        return parse_issues(data, source, discovered_at)
    if stripped.startswith(("[", "{")):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return parse_log(text, source, discovered_at)
        return parse_issues(data, source, discovered_at)
    return parse_log(text, source, discovered_at)


def read_events(path):
    path = Path(path)
    if not path.exists():
        return []
    rows = []
    with path.open(encoding="utf-8-sig") as handle:
        for number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                raise ValueError(f"invalid discovered row at line {number}")
            rows.append(row)
    return rows


def _write_events(output, rows):
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.name + f".{os.getpid()}.tmp")
    text = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, output)
    except OSError:
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError as cleanup_exc:
                print(f"discovery: cannot remove temp file {temporary}: {cleanup_exc}",
                      file=sys.stderr)
        raise


def gh_issues(repo):
    if not isinstance(repo, str) or not REPO.fullmatch(repo):
        raise ValueError("invalid repo")
    try:
        proc = subprocess.run(
            ["gh", "issue", "list", "--repo", repo, "--state", "open",
             "--limit", "1000", "--json", "number,title,url,state"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            shell=False, check=False)
    except FileNotFoundError as exc:
        raise RuntimeError("gh CLI not found in PATH") from exc
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[:200] or f"gh exit {proc.returncode}")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise ValueError("invalid gh output") from exc
    if not isinstance(data, list):
        raise ValueError("invalid gh output")
    return data


def _source_label(path, root):
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _resolve_input(name, root):
    path = Path(name)
    if not path.is_absolute():
        path = root / path
    if not path.is_file():
        raise FileNotFoundError(f"input file not found: {name}")
    return path.resolve(strict=True)


def collect(root, inputs=None, gh_repo=None, output=None, issues_files=None):
    root_path = Path(root)
    if not root_path.is_dir():
        raise FileNotFoundError(f"root directory not found: {root}")
    root_path = root_path.resolve()
    input_paths = [_resolve_input(name, root_path) for name in (inputs or [])]
    issue_paths = [_resolve_input(name, root_path) for name in (issues_files or [])]
    if not input_paths and not issue_paths and not gh_repo:
        raise NoSourcesError(
            "no input sources: pass --input, --issues-file or --gh-repo")
    stamp = now_iso()
    events = []
    source_labels = []
    for path in input_paths:
        source = _source_label(path, root_path)
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        events.extend(_classify_and_parse(path, source, text, stamp))
        source_labels.append(source)
    for path in issue_paths:
        source = _source_label(path, root_path)
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON in {source}: {exc}") from exc
        events.extend(parse_issues(data, source, stamp))
        source_labels.append(source)
    if gh_repo:
        source = f"gh:{gh_repo}"
        events.extend(parse_issues(gh_issues(gh_repo), source, stamp))
        source_labels.append(source)
    output_path = Path(output) if output else DEFAULT_OUTPUT
    if not output_path.is_absolute():
        output_path = root_path / output_path
    existing_rows = read_events(output_path)
    merged = {}
    for row in existing_rows:
        merged.setdefault(row["id"], row)
    new_count = 0
    for event in events:
        if event["id"] not in merged:
            merged[event["id"]] = event
            new_count += 1
    rows = sorted(merged.values(), key=lambda row: (
        str(row.get("source", "")), str(row.get("kind", "")),
        str(row.get("detail", "")), row["id"]))
    if rows != existing_rows or not output_path.exists():
        _write_events(output_path, rows)
    by_kind = {}
    for row in rows:
        kind = str(row.get("kind", "unknown"))
        by_kind[kind] = by_kind.get(kind, 0) + 1
    return {
        "events": len(rows),
        "new": new_count,
        "output": str(output_path),
        "sources": source_labels,
        "by_kind": dict(sorted(by_kind.items())),
    }


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8")
            except (OSError, ValueError) as exc:
                print(f"discovery: stream reconfigure failed: {type(exc).__name__}: {exc}",
                      file=sys.stderr)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    collect_cmd = sub.add_parser("collect", help="collect problem events into discovered.jsonl")
    collect_cmd.add_argument("--root", required=True)
    collect_cmd.add_argument("--input", action="extend", nargs="+", default=[])
    collect_cmd.add_argument("--issues-file", action="extend", nargs="+", default=[])
    collect_cmd.add_argument("--gh-repo", default="")
    collect_cmd.add_argument("--output")
    collect_cmd.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = collect(args.root, inputs=args.input, gh_repo=args.gh_repo or None,
                         output=args.output, issues_files=args.issues_file)
    except NoSourcesError as exc:
        print(f"discovery refused: {exc}", file=sys.stderr)
        return 1
    except (OSError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"discovery failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"discovery: events={result['events']} new={result['new']} "
              f"output={result['output']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
