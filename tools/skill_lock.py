"""Content-hash lock and quarantine status for skill directories.

Scans every file of every skill under <root>/skills (full traversal, no
truncation), hashes it with SHA-256 and stores a snapshot in
skills.lock.json (strict JSON, schema 1). New skills and changed trees are
quarantined; approve only works while the recorded hash matches the disk;
revoke marks a skill as revoked; verify returns exit 1 on any byte change.
Forbidden content (binaries, archives, symlinks/junctions, unapproved URLs,
hidden/bidi Unicode, invalid UTF-8) is refused via tools/skills_security.py.

CLI:
  python tools\\skill_lock.py lock [--root DIR] [--lock FILE]
  python tools\\skill_lock.py verify [--root DIR] [--lock FILE]
  python tools\\skill_lock.py approve <name> --by <who> [--root DIR] [--lock FILE]
  python tools\\skill_lock.py revoke <name> [--root DIR] [--lock FILE]
  python tools\\skill_lock.py status [--json] [--root DIR] [--lock FILE]

The default lock file is <root>/skills.lock.json.
Exit codes: 0 ok, 1 findings/hash mismatch/refusal, 2 input or lock error.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

_TOOLS = str(Path(__file__).resolve().parent)
if _TOOLS not in sys.path:
    sys.path.insert(0, _TOOLS)

import skills_security

ROOT = Path(__file__).resolve().parents[1]
LOCK_NAME = "skills.lock.json"
SCHEMA = 1
STATUSES = ("quarantined", "approved", "revoked")
DEFAULT_POLICY = {"tools": [], "network": [], "write": []}
POLICY_KEYS = ("tools", "network", "write")
RECORD_KEYS = {
    "name", "version", "origin", "files", "tree_sha256",
    "policy", "status", "reviewed_by", "evals",
}
HASH_RE = re.compile(r"^[0-9a-f]{64}$")
CASE_RE = re.compile(r"^###\s+(?:Кейс|Case)\s+(\d+)", re.M)
MAX_VERSION_LEN = 64
MAX_REVIEWER_LEN = 128
CHUNK_SIZE = 1024 * 1024


class LockError(Exception):
    """Invalid lock file, schema or command input."""


def _finding(rule, path, message, line=0):
    return {"rule": rule, "severity": "FAIL", "path": path, "line": line, "message": message}


def _dedupe(findings):
    seen, result = set(), []
    for finding in findings:
        key = (finding.get("rule"), finding.get("path"),
               finding.get("line"), finding.get("message"))
        if key in seen:
            continue
        seen.add(key)
        result.append(finding)
    result.sort(key=lambda f: (f.get("path", ""), f.get("line", 0),
                                f.get("rule", ""), f.get("message", "")))
    return result


def sha256_file(path):
    """Hash the whole file in chunks; never truncates."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while True:
            chunk = handle.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def compute_tree_sha256(files):
    """SHA-256 of sorted path+hash pairs.

    For every pair in sorted path order the bytes
    ``<path>\\0<hash>\\n`` are fed to SHA-256.
    """
    digest = hashlib.sha256()
    for relative in sorted(files):
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(files[relative].encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def _frontmatter(text):
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines[:10]) if line.strip() == "---"), None)
    if start is None:
        return {}
    end = next((i for i in range(start + 1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return {}
    data = {}
    for line in lines[start + 1:end]:
        match = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if match and match.group(1) not in data:
            value = match.group(2).strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            data[match.group(1)] = value
    return data


def _skill_evals(skill_dir, name):
    path = Path(skill_dir) / "evals.md"
    if not path.is_file() or skills_security._is_reparse(path):
        return []
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return []
    result = []
    for number in CASE_RE.findall(text):
        case_id = f"{name}-{int(number):02d}"
        if case_id not in result:
            result.append(case_id)
    return result


def _git_commit(root):
    try:
        blocked = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX",
                   "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"}
        env = {key: value for key, value in os.environ.items() if key.upper() not in blocked}
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=5, check=False, env=env)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    commit = (proc.stdout or "").strip()
    return commit if proc.returncode == 0 and commit else "unknown"


def scan_skill(skill_dir):
    """Hash all files of one skill; skip reparse points and record findings."""
    skill_dir = Path(skill_dir)
    rel_dir = f"skills/{skill_dir.name}"
    files, findings = {}, []
    if skills_security._is_reparse(skill_dir):
        return files, [_finding("symlink-not-allowed", rel_dir,
                                 "skill directory is a symlink/junction")]
    for current, dirs, names in os.walk(skill_dir, followlinks=False):
        base = Path(current)
        keep = []
        for name in sorted(dirs):
            candidate = base / name
            rel = candidate.relative_to(skill_dir).as_posix()
            if skills_security._is_reparse(candidate):
                findings.append(_finding("symlink-not-allowed", f"{rel_dir}/{rel}",
                                          "directory is a symlink/junction"))
                continue
            keep.append(name)
        dirs[:] = keep
        for name in sorted(names):
            path = base / name
            rel = path.relative_to(skill_dir).as_posix()
            full_rel = f"{rel_dir}/{rel}"
            if skills_security._is_reparse(path):
                findings.append(_finding("symlink-not-allowed", full_rel,
                                          "file is a symlink/junction"))
                continue
            try:
                files[rel] = sha256_file(path)
            except OSError as exc:
                findings.append(_finding("unreadable-file", full_rel,
                                          f"cannot read file: {type(exc).__name__}"))
                continue
    return files, findings


def scan_skills_tree(root):
    root = Path(root)
    if not root.is_dir():
        raise LockError(f"root does not exist: {root}")
    skills_dir = root / "skills"
    if skills_security._is_reparse(skills_dir):
        audit = skills_security.audit_skills(root)
        return {"root": root, "skills": {}, "findings": _dedupe(audit["findings"])}
    if not skills_dir.is_dir():
        raise LockError(f"skills directory does not exist: {skills_dir}")
    audit = skills_security.audit_skills(root)
    findings = list(audit["findings"])
    skills = {}
    for entry in sorted(skills_dir.iterdir(), key=lambda p: p.name):
        if skills_security._is_reparse(entry):
            findings.append(_finding("symlink-not-allowed", f"skills/{entry.name}",
                                      "entry is a symlink/junction"))
            continue
        if not entry.is_dir():
            continue
        files, scan_findings = scan_skill(entry)
        findings.extend(scan_findings)
        skills[entry.name] = files
    return {"root": root, "skills": skills, "findings": _dedupe(findings)}


def build_record(skill_dir, files, previous, commit):
    skill_dir = Path(skill_dir)
    name = skill_dir.name
    skill_md = skill_dir / "SKILL.md"
    version = None
    if skill_md.is_file() and not skills_security._is_reparse(skill_md):
        try:
            front = _frontmatter(skill_md.read_bytes().decode("utf-8-sig"))
        except (OSError, UnicodeDecodeError):
            front = {}
        version = front.get("version") or None
    if not version and previous:
        version = previous.get("version")
    if not version:
        version = "1.0.0"
    if len(version) > MAX_VERSION_LEN:
        raise LockError(f"{name}: version is too long")
    tree = compute_tree_sha256(files)
    if previous is None:
        status, reviewed_by = "quarantined", None
    elif previous["files"] == files and previous["tree_sha256"] == tree:
        status, reviewed_by = previous["status"], previous["reviewed_by"]
    else:
        status, reviewed_by = "quarantined", None
    policy = {"tools": [], "network": [], "write": []}
    if previous and isinstance(previous.get("policy"), dict):
        for key in POLICY_KEYS:
            policy[key] = list(previous["policy"][key])
    return {
        "name": name,
        "version": version,
        "origin": {"type": "local", "commit": commit},
        "files": dict(sorted(files.items())),
        "tree_sha256": tree,
        "policy": policy,
        "status": status,
        "reviewed_by": reviewed_by,
        "evals": _skill_evals(skill_dir, name),
    }


def _no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key: {key}")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError(f"invalid JSON constant: {value}")


def validate_record(raw):
    if not isinstance(raw, dict):
        raise LockError("skill record must be an object")
    missing = RECORD_KEYS - set(raw)
    extra = set(raw) - RECORD_KEYS
    if missing or extra:
        raise LockError(f"skill record fields mismatch: missing={sorted(missing)} extra={sorted(extra)}")
    name = raw["name"]
    if not isinstance(name, str) or not skills_security.NAME.fullmatch(name):
        raise LockError(f"invalid skill name: {name!r}")
    version = raw["version"]
    if (not isinstance(version, str) or not version.strip()
            or len(version) > MAX_VERSION_LEN):
        raise LockError(f"{name}: invalid version")
    origin = raw["origin"]
    if not isinstance(origin, dict) or set(origin) != {"type", "commit"}:
        raise LockError(f"{name}: invalid origin")
    if not isinstance(origin["type"], str) or not origin["type"].strip():
        raise LockError(f"{name}: invalid origin.type")
    commit = origin["commit"]
    if commit is not None and (not isinstance(commit, str) or not commit.strip()):
        raise LockError(f"{name}: invalid origin.commit")
    files = raw["files"]
    if not isinstance(files, dict) or not files:
        raise LockError(f"{name}: files must be a non-empty object")
    clean_files = {}
    for relative, digest in files.items():
        if (not isinstance(relative, str) or not relative or "\\" in relative
                or ":" in relative or relative.startswith("/")
                or ".." in relative.split("/")):
            raise LockError(f"{name}: unsafe file path: {relative!r}")
        if not isinstance(digest, str) or not HASH_RE.fullmatch(digest):
            raise LockError(f"{name}: invalid hash for {relative}")
        clean_files[relative] = digest
    tree = raw["tree_sha256"]
    if not isinstance(tree, str) or not HASH_RE.fullmatch(tree):
        raise LockError(f"{name}: invalid tree_sha256")
    if compute_tree_sha256(clean_files) != tree:
        raise LockError(f"{name}: tree_sha256 does not match files")
    policy = raw["policy"]
    if not isinstance(policy, dict) or set(policy) != set(POLICY_KEYS):
        raise LockError(f"{name}: invalid policy")
    clean_policy = {}
    for key in POLICY_KEYS:
        value = policy[key]
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise LockError(f"{name}: invalid policy.{key}")
        clean_policy[key] = list(value)
    status = raw["status"]
    if status not in STATUSES:
        raise LockError(f"{name}: invalid status: {status!r}")
    reviewed_by = raw["reviewed_by"]
    if reviewed_by is not None and (
            not isinstance(reviewed_by, str) or not reviewed_by.strip()
            or len(reviewed_by) > MAX_REVIEWER_LEN):
        raise LockError(f"{name}: invalid reviewed_by")
    evals = raw["evals"]
    if not isinstance(evals, list) or any(not isinstance(item, str) for item in evals):
        raise LockError(f"{name}: invalid evals")
    return {
        "name": name,
        "version": version,
        "origin": {"type": origin["type"], "commit": commit},
        "files": clean_files,
        "tree_sha256": tree,
        "policy": clean_policy,
        "status": status,
        "reviewed_by": reviewed_by,
        "evals": list(evals),
    }


def validate_lock(data):
    if not isinstance(data, dict):
        raise LockError("lock must be a JSON object")
    if set(data) != {"schema", "skills"}:
        raise LockError("lock must contain exactly 'schema' and 'skills'")
    if isinstance(data["schema"], bool) or data["schema"] != SCHEMA:
        raise LockError(f"unsupported schema: {data['schema']!r}")
    if not isinstance(data["skills"], list):
        raise LockError("skills must be a list")
    records, seen = [], set()
    for raw in data["skills"]:
        record = validate_record(raw)
        if record["name"] in seen:
            raise LockError(f"duplicate skill: {record['name']}")
        seen.add(record["name"])
        records.append(record)
    return {"schema": SCHEMA, "skills": records}


def load_lock(path):
    path = Path(path)
    if not path.is_file():
        raise LockError(f"lock file not found: {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise LockError(f"cannot read lock file: {exc}") from exc
    try:
        data = json.loads(text, object_pairs_hook=_no_duplicate_keys,
                          parse_constant=_reject_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise LockError(f"invalid lock JSON: {exc}") from exc
    return validate_lock(data)


def save_lock(path, document):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    payload = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    try:
        tmp.write_text(payload, encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _diff_files(old, new):
    changes = []
    for relative in sorted(set(old) | set(new)):
        if relative not in old:
            changes.append(f"+{relative}")
        elif relative not in new:
            changes.append(f"-{relative}")
        elif old[relative] != new[relative]:
            changes.append(f"~{relative}")
    return changes


def _skill_from_path(path):
    parts = str(path).split("/")
    if len(parts) >= 2 and parts[0] == "skills":
        return parts[1]
    return None


def _status_counts(records):
    counts = {status: 0 for status in STATUSES}
    for record in records:
        counts[record["status"]] += 1
    return counts


def lock_skills(root, lock_path):
    root = Path(root)
    lock_path = Path(lock_path)
    scanned = scan_skills_tree(root)
    if scanned["findings"]:
        return {"ok": False, "code": 1, "findings": scanned["findings"],
                "skills": [], "removed": [], "lock": str(lock_path)}
    existing = load_lock(lock_path) if lock_path.exists() else {"schema": SCHEMA, "skills": []}
    previous = {record["name"]: record for record in existing["skills"]}
    commit = _git_commit(root)
    records = []
    for name in sorted(scanned["skills"]):
        skill_dir = root / "skills" / name
        records.append(build_record(skill_dir, scanned["skills"][name],
                                     previous.get(name), commit))
    removed = sorted(set(previous) - set(scanned["skills"]))
    document = {"schema": SCHEMA, "skills": records}
    save_lock(lock_path, document)
    return {"ok": True, "code": 0, "findings": [],
            "skills": records, "removed": removed, "lock": str(lock_path)}


def verify_skills(root, lock_path):
    root = Path(root)
    lock_path = Path(lock_path)
    document = load_lock(lock_path)
    scanned = scan_skills_tree(root)
    findings = list(scanned["findings"])
    actual = scanned["skills"]
    locked = {record["name"]: record for record in document["skills"]}
    bad, diffs = set(), {}
    dirty = False
    for record in document["skills"]:
        name = record["name"]
        files = actual.get(name)
        if files is None:
            bad.add(name)
            findings.append(_finding("missing-skill", f"skills/{name}",
                                      "skill is missing on disk"))
            if record["status"] != "quarantined" or record["reviewed_by"] is not None:
                record["status"] = "quarantined"
                record["reviewed_by"] = None
                dirty = True
            continue
        tree = compute_tree_sha256(files)
        if files != record["files"] or tree != record["tree_sha256"]:
            bad.add(name)
            changes = _diff_files(record["files"], files)
            diffs[name] = changes
            shown = ", ".join(changes[:10])
            if len(changes) > 10:
                shown += f", ... (+{len(changes) - 10})"
            findings.append(_finding("hash-mismatch", f"skills/{name}",
                                      f"changed files: {shown or 'tree hash differs'}"))
            if record["status"] != "quarantined" or record["reviewed_by"] is not None:
                record["status"] = "quarantined"
                record["reviewed_by"] = None
                dirty = True
        elif record["status"] == "revoked":
            bad.add(name)
            findings.append(_finding("revoked-skill", f"skills/{name}",
                                      "skill is revoked"))
    for name in sorted(set(actual) - set(locked)):
        bad.add(name)
        findings.append(_finding("unlocked-skill", f"skills/{name}",
                                  "skill is not in lock file; run lock"))
    for finding in scanned["findings"]:
        name = _skill_from_path(finding.get("path", ""))
        if name in locked:
            bad.add(name)
            record = locked[name]
            if record["status"] != "quarantined" or record["reviewed_by"] is not None:
                record["status"] = "quarantined"
                record["reviewed_by"] = None
                dirty = True
    if dirty:
        save_lock(lock_path, document)
    findings = _dedupe(findings)
    rows = [{
        "name": record["name"],
        "status": record["status"],
        "ok": record["name"] not in bad,
        "changed": diffs.get(record["name"], []),
        "tree_sha256": record["tree_sha256"],
    } for record in document["skills"]]
    ok = not findings
    return {"ok": ok, "code": 0 if ok else 1, "findings": findings,
            "skills": rows, "lock": str(lock_path)}


def approve_skill(root, lock_path, name, by):
    if not isinstance(by, str) or not by.strip() or len(by.strip()) > MAX_REVIEWER_LEN:
        raise LockError("--by must be a non-empty string up to 128 characters")
    by = by.strip()
    root = Path(root)
    lock_path = Path(lock_path)
    document = load_lock(lock_path)
    record = next((r for r in document["skills"] if r["name"] == name), None)
    if record is None:
        return {"ok": False, "code": 1, "findings": [],
                "reason": f"unknown skill: {name}"}
    scanned = scan_skills_tree(root)
    files = scanned["skills"].get(name)
    skill_findings = [finding for finding in scanned["findings"]
                       if _skill_from_path(finding.get("path", "")) == name]
    if files is None:
        record["status"] = "quarantined"
        record["reviewed_by"] = None
        save_lock(lock_path, document)
        return {"ok": False, "code": 1, "findings": skill_findings,
                "reason": f"skill is missing on disk: {name}"}
    if skill_findings:
        record["status"] = "quarantined"
        record["reviewed_by"] = None
        save_lock(lock_path, document)
        return {"ok": False, "code": 1, "findings": skill_findings,
                "reason": f"security findings for {name}"}
    tree = compute_tree_sha256(files)
    if files != record["files"] or tree != record["tree_sha256"]:
        changes = _diff_files(record["files"], files)
        record["status"] = "quarantined"
        record["reviewed_by"] = None
        save_lock(lock_path, document)
        return {"ok": False, "code": 1, "findings": [],
                "reason": f"hash mismatch for {name}: {', '.join(changes[:10]) or 'tree hash differs'}"}
    if record["status"] == "revoked":
        return {"ok": False, "code": 1, "findings": [],
                "reason": f"skill is revoked: {name}; lock changed tree to re-review"}
    record["status"] = "approved"
    record["reviewed_by"] = by
    save_lock(lock_path, document)
    return {"ok": True, "code": 0, "findings": [], "skill": record}


def revoke_skill(root, lock_path, name):
    document = load_lock(lock_path)
    record = next((r for r in document["skills"] if r["name"] == name), None)
    if record is None:
        return {"ok": False, "code": 1, "reason": f"unknown skill: {name}"}
    record["status"] = "revoked"
    save_lock(lock_path, document)
    return {"ok": True, "code": 0, "skill": record}


def lock_status(root, lock_path):
    document = load_lock(lock_path)
    return {"ok": True, "code": 0, "schema": document["schema"],
            "skills": document["skills"]}


def _print_findings(findings):
    for finding in findings:
        print(f"FAIL: {finding['rule']}: {finding['path']}:{finding['line']}: "
              f"{finding['message']}")


def _add_common(parser, suppress=False):
    default = argparse.SUPPRESS if suppress else None
    parser.add_argument("--root", default=default, help="project root (default: repo root)")
    parser.add_argument("--lock", default=default,
                         help="lock file (default: <root>/skills.lock.json)")


def _resolve_paths(args):
    root = Path(args.root) if getattr(args, "root", None) else ROOT
    lock = Path(args.lock) if getattr(args, "lock", None) else root / LOCK_NAME
    return root, lock


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    _add_common(parser)
    sub = parser.add_subparsers(dest="command", required=True)
    p_lock = sub.add_parser("lock", help="hash skills and update the lock file")
    _add_common(p_lock, suppress=True)
    p_verify = sub.add_parser("verify", help="verify skills against the lock file")
    _add_common(p_verify, suppress=True)
    p_approve = sub.add_parser("approve", help="approve a skill with an unchanged hash")
    p_approve.add_argument("name")
    p_approve.add_argument("--by", required=True)
    _add_common(p_approve, suppress=True)
    p_revoke = sub.add_parser("revoke", help="revoke a skill")
    p_revoke.add_argument("name")
    _add_common(p_revoke, suppress=True)
    p_status = sub.add_parser("status", help="show lock status")
    p_status.add_argument("--json", action="store_true")
    _add_common(p_status, suppress=True)
    args = parser.parse_args(argv)
    root, lock_path = _resolve_paths(args)
    try:
        if args.command == "lock":
            result = lock_skills(root, lock_path)
            if not result["ok"]:
                _print_findings(result["findings"])
                print(f"skill-lock: lock refused, findings {len(result['findings'])}")
                return result["code"]
            counts = _status_counts(result["skills"])
            for record in result["skills"]:
                print(f"{record['name']}: {record['status']} tree={record['tree_sha256'][:12]}")
            for name in result["removed"]:
                print(f"removed: {name}")
            print(f"skill-lock: locked {len(result['skills'])} skills "
                  f"(quarantined {counts['quarantined']}, approved {counts['approved']}, "
                  f"revoked {counts['revoked']}) -> {lock_path}")
            return 0
        if args.command == "verify":
            result = verify_skills(root, lock_path)
            for row in result["skills"]:
                state = "OK" if row["ok"] else "FAIL"
                extra = f" changed={','.join(row['changed'])}" if row["changed"] else ""
                print(f"{state}: {row['name']}: {row['status']}{extra}")
            _print_findings(result["findings"])
            print(f"skill-lock verify: {len(result['skills'])} skills, "
                  f"findings {len(result['findings'])}")
            return result["code"]
        if args.command == "approve":
            result = approve_skill(root, lock_path, args.name, args.by)
            _print_findings(result.get("findings", []))
            if result["ok"]:
                record = result["skill"]
                print(f"approved: {record['name']} by {record['reviewed_by']} "
                      f"(status {record['status']})")
                return 0
            print(f"FAIL: approve refused: {result['reason']}")
            return result["code"]
        if args.command == "revoke":
            result = revoke_skill(root, lock_path, args.name)
            if not result["ok"]:
                print(f"FAIL: revoke refused: {result['reason']}")
                return result["code"]
            print(f"revoked: {result['skill']['name']} (status {result['skill']['status']})")
            return 0
        result = lock_status(root, lock_path)
        if args.json:
            print(json.dumps({"schema": result["schema"], "skills": result["skills"]},
                              ensure_ascii=False, indent=2))
        else:
            counts = _status_counts(result["skills"])
            for record in result["skills"]:
                reviewed = record["reviewed_by"] or "-"
                print(f"{record['name']}: {record['status']} version={record['version']} "
                      f"reviewed_by={reviewed} files={len(record['files'])} "
                      f"tree={record['tree_sha256'][:12]}")
            print(f"skill-lock status: {len(result['skills'])} skills "
                  f"(quarantined {counts['quarantined']}, approved {counts['approved']}, "
                  f"revoked {counts['revoked']})")
        return 0
    except LockError as exc:
        print(f"skill-lock failed: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print(f"skill-lock failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
