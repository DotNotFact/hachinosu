import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "skill_lock.py"
sys.path.insert(0, str(ROOT / "tools"))
import skill_lock


class SkillLockTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def skill_md(self, name="alpha", version=None):
        lines = ["---", f"name: {name}"]
        if version:
            lines.append(f"version: {version}")
        lines.extend(["description: Test skill. Not for production.", "---", f"# {name}", ""])
        return "\n".join(lines)

    def make_skill(self, root, name="alpha", body=None, files=None):
        root = Path(root)
        skill = root / "skills" / name
        skill.mkdir(parents=True, exist_ok=True)
        if body is None:
            body = self.skill_md(name)
        (skill / "SKILL.md").write_text(body, encoding="utf-8")
        for relative, data in (files or {}).items():
            path = skill / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(data, bytes):
                path.write_bytes(data)
            else:
                path.write_text(data, encoding="utf-8")
        return skill

    def run_cli(self, *args, root=None, lock=None):
        command = [sys.executable, "-B", "-X", "utf8", str(TOOL), *args]
        if root is not None:
            command.extend(["--root", str(root)])
        if lock is not None:
            command.extend(["--lock", str(lock)])
        return subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8",
            errors="replace", cwd=str(self.root), check=False)

    def read_lock(self, root=None):
        path = Path(root or self.root) / "skills.lock.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def status_map(self, root=None):
        proc = self.run_cli("status", "--json", root=root or self.root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        return {record["name"]: record for record in data["skills"]}

    def assert_lock_refused(self, root, expected_rule):
        proc = self.run_cli("lock", root=root)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(expected_rule, proc.stdout)
        self.assertFalse((Path(root) / "skills.lock.json").exists())

    def test_lock_clean_tree_then_verify_ok(self):
        self.make_skill(
            self.root, "alpha", body=self.skill_md("alpha", "2.1.0"),
            files={"references/notes.md": "nested text\n", "scripts/util.py": "print(1)\n"})
        self.make_skill(
            self.root, "beta",
            files={"evals.md": "### Кейс 1: one\n**prompt:** x\n### Кейс 2: two\n"})
        proc = self.run_cli("lock", root=self.root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        lock_path = self.root / "skills.lock.json"
        self.assertTrue(lock_path.is_file())
        document = self.read_lock()
        self.assertEqual(document["schema"], 1)
        records = {record["name"]: record for record in document["skills"]}
        self.assertEqual(sorted(records), ["alpha", "beta"])
        for name, record in records.items():
            self.assertEqual(set(record), skill_lock.RECORD_KEYS)
            self.assertEqual(record["status"], "quarantined")
            self.assertIsNone(record["reviewed_by"])
            self.assertEqual(record["origin"]["type"], "local")
            self.assertTrue(record["origin"]["commit"])
            self.assertEqual(record["policy"], {"tools": [], "network": [], "write": []})
            self.assertEqual(record["tree_sha256"],
                             skill_lock.compute_tree_sha256(record["files"]))
            self.assertTrue(skill_lock.HASH_RE.fullmatch(record["tree_sha256"]))
        alpha = records["alpha"]
        self.assertEqual(alpha["version"], "2.1.0")
        expected = hashlib.sha256(
            (self.root / "skills/alpha/SKILL.md").read_bytes()).hexdigest()
        self.assertEqual(alpha["files"]["SKILL.md"], expected)
        self.assertEqual(alpha["evals"], [])
        beta = records["beta"]
        self.assertEqual(beta["version"], "1.0.0")
        self.assertEqual(beta["evals"], ["beta-01", "beta-02"])
        proc = self.run_cli("verify", root=self.root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("findings 0", proc.stdout)
        self.assertIn("alpha: quarantined", proc.stdout)

    def test_root_and_lock_options_before_and_after_command(self):
        self.make_skill(self.root, "alpha")
        custom = self.root / "nested" / "custom.lock.json"
        proc = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(TOOL), "--root", str(self.root),
             "--lock", str(custom), "lock"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(self.root), check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(custom.is_file())
        self.assertFalse((self.root / "skills.lock.json").exists())
        proc = self.run_cli("verify", root=self.root, lock=custom)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        proc = self.run_cli("status", "--json", root=self.root, lock=custom)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["schema"], 1)

    def test_byte_change_quarantines_and_fails_verify(self):
        skill = self.make_skill(self.root, "alpha")
        self.assertEqual(self.run_cli("lock", root=self.root).returncode, 0)
        self.assertEqual(
            self.run_cli("approve", "alpha", "--by", "alice", root=self.root).returncode, 0)
        self.assertEqual(self.run_cli("verify", root=self.root).returncode, 0)
        original = (skill / "SKILL.md").read_bytes()
        (skill / "SKILL.md").write_bytes(original + b" ")
        proc = self.run_cli("verify", root=self.root)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("hash-mismatch", proc.stdout)
        self.assertIn("quarantined", proc.stdout)
        record = self.read_lock()["skills"][0]
        self.assertEqual(record["status"], "quarantined")
        self.assertIsNone(record["reviewed_by"])
        self.assertEqual(record["files"]["SKILL.md"], hashlib.sha256(original).hexdigest())
        self.assertEqual(self.run_cli("verify", root=self.root).returncode, 1)
        self.assertEqual(self.run_cli("lock", root=self.root).returncode, 0)
        record = self.read_lock()["skills"][0]
        self.assertEqual(record["status"], "quarantined")
        self.assertEqual(record["files"]["SKILL.md"],
                         hashlib.sha256(original + b" ").hexdigest())
        self.assertEqual(self.run_cli("verify", root=self.root).returncode, 0)
        self.assertEqual(
            self.run_cli("approve", "alpha", "--by", "bob", root=self.root).returncode, 0)
        self.assertEqual(self.run_cli("verify", root=self.root).returncode, 0)

    def test_added_removed_files_new_and_missing_skill(self):
        skill = self.make_skill(self.root, "alpha")
        self.assertEqual(self.run_cli("lock", root=self.root).returncode, 0)
        (skill / "references").mkdir()
        (skill / "references" / "new.md").write_text("new\n", encoding="utf-8")
        proc = self.run_cli("verify", root=self.root)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("+references/new.md", proc.stdout)
        self.assertEqual(self.run_cli("lock", root=self.root).returncode, 0)
        self.assertEqual(self.run_cli("verify", root=self.root).returncode, 0)
        (skill / "references" / "new.md").unlink()
        proc = self.run_cli("verify", root=self.root)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("-references/new.md", proc.stdout)
        self.assertEqual(self.run_cli("lock", root=self.root).returncode, 0)
        self.make_skill(self.root, "beta")
        proc = self.run_cli("verify", root=self.root)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("unlocked-skill", proc.stdout)
        self.assertEqual(self.run_cli("lock", root=self.root).returncode, 0)
        statuses = {record["name"]: record["status"]
                    for record in self.read_lock()["skills"]}
        self.assertEqual(statuses, {"alpha": "quarantined", "beta": "quarantined"})
        self.assertEqual(self.run_cli("verify", root=self.root).returncode, 0)
        shutil.rmtree(self.root / "skills" / "alpha")
        proc = self.run_cli("verify", root=self.root)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("missing-skill", proc.stdout)

    def test_approve_revoke_status_and_hash_gate(self):
        self.make_skill(self.root, "alpha")
        self.make_skill(self.root, "beta")
        self.assertEqual(self.run_cli("lock", root=self.root).returncode, 0)
        proc = self.run_cli("approve", "alpha", "--by", "alice", root=self.root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("approved", proc.stdout)
        proc = self.run_cli("status", root=self.root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("alpha: approved", proc.stdout)
        self.assertIn("beta: quarantined", proc.stdout)
        records = self.status_map()
        self.assertEqual(records["alpha"]["status"], "approved")
        self.assertEqual(records["alpha"]["reviewed_by"], "alice")
        self.assertEqual(records["beta"]["status"], "quarantined")
        self.assertEqual(
            self.run_cli("approve", "missing", "--by", "alice", root=self.root).returncode, 1)
        self.assertEqual(self.run_cli("revoke", "missing", root=self.root).returncode, 1)
        proc = self.run_cli("revoke", "alpha", root=self.root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.status_map()["alpha"]["status"], "revoked")
        proc = self.run_cli("verify", root=self.root)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("revoked-skill", proc.stdout)
        self.assertEqual(
            self.run_cli("approve", "alpha", "--by", "bob", root=self.root).returncode, 1)
        self.assertEqual(self.run_cli("lock", root=self.root).returncode, 0)
        self.assertEqual(self.status_map()["alpha"]["status"], "revoked")
        skill = self.root / "skills" / "beta" / "SKILL.md"
        skill.write_text(skill.read_text(encoding="utf-8") + "x", encoding="utf-8")
        proc = self.run_cli("approve", "beta", "--by", "bob", root=self.root)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("hash mismatch", proc.stdout)
        self.assertEqual(self.status_map()["beta"]["status"], "quarantined")
        self.assertEqual(
            self.run_cli("approve", "beta", "--by", "   ", root=self.root).returncode, 2)

    def test_full_traversal_hashes_every_file(self):
        payload = b"a" * 300_000
        self.make_skill(self.root, "alpha", files={
            "references/deep/notes.md": "deep\n",
            "assets/data.txt": payload,
            "scripts/mod.py": "value = 1\n",
        })
        proc = self.run_cli("lock", root=self.root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        record = self.read_lock()["skills"][0]
        self.assertEqual(set(record["files"]), {
            "SKILL.md", "references/deep/notes.md",
            "assets/data.txt", "scripts/mod.py",
        })
        self.assertEqual(record["files"]["assets/data.txt"],
                         hashlib.sha256(payload).hexdigest())

    def test_binary_and_archive_are_refused(self):
        cases = (
            ("exe", "binary", {"scripts/tool.exe": b"MZ" + b"\x00" * 32}, "forbidden-file"),
            ("png", "pic", {"examples/pic.png": b"not a png"}, "invalid-binary-magic"),
            ("zip", "archive", {"scripts/payload.zip": b"PK\x03\x04" + b"\x00" * 16},
             "forbidden-file"),
        )
        for label, name, files, rule in cases:
            with self.subTest(label=label):
                root = self.root / label
                self.make_skill(root, name, files=files)
                self.assert_lock_refused(root, rule)

    def test_hidden_unicode_bidi_url_and_invalid_utf8_are_refused(self):
        cases = (
            ("zero-width", {"body": self.skill_md("evil") + "Zero\u200bwidth\n"},
             "hidden-unicode"),
            ("bidi", {"body": self.skill_md("evil") + "text \u202e reversed\n"},
             "hidden-unicode"),
            ("url", {"body": self.skill_md("evil") + "See https://evil.example/x\n"},
             "external-url"),
            ("encoding", {"files": {"references/bad.md": b"\xff\xfe\x00"}},
             "invalid-encoding"),
            ("hidden-file", {"files": {".secret.py": "x = 1\n"}}, "hidden-file"),
        )
        for label, kwargs, rule in cases:
            with self.subTest(label=label):
                root = self.root / label
                self.make_skill(root, "evil", **kwargs)
                self.assert_lock_refused(root, rule)

    def test_refusal_does_not_overwrite_existing_lock(self):
        skill = self.make_skill(self.root, "alpha")
        self.assertEqual(self.run_cli("lock", root=self.root).returncode, 0)
        lock_path = self.root / "skills.lock.json"
        original = lock_path.read_text(encoding="utf-8")
        scripts = skill / "scripts"
        scripts.mkdir()
        (scripts / "evil.exe").write_bytes(b"MZ" + b"\x00" * 16)
        self.assertEqual(self.run_cli("lock", root=self.root).returncode, 1)
        self.assertEqual(lock_path.read_text(encoding="utf-8"), original)

    @unittest.skipUnless(sys.platform == "win32", "NTFS junction test is Windows-only")
    def test_junction_is_refused(self):
        root = self.root / "inside"
        self.make_skill(root, "evil")
        external = root / "external"
        external.mkdir()
        (external / "data.md").write_text("external\n", encoding="utf-8")
        link = root / "skills" / "evil" / "linked"
        made = subprocess.run(
            ["cmd", "/d", "/s", "/c", "mklink", "/J", str(link), str(external)],  # approval-scan: allow cmd-shell - NTFS junction fixture
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        try:
            proc = self.run_cli("lock", root=root)
        finally:
            link.rmdir()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("symlink-not-allowed", proc.stdout)
        self.assertFalse((root / "skills.lock.json").exists())

        root = self.root / "skilldir"
        (root / "skills").mkdir(parents=True)
        external = root / "external"
        external.mkdir()
        (external / "SKILL.md").write_text(self.skill_md("linked"), encoding="utf-8")
        link = root / "skills" / "linked"
        made = subprocess.run(
            ["cmd", "/d", "/s", "/c", "mklink", "/J", str(link), str(external)],  # approval-scan: allow cmd-shell - NTFS junction fixture
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        try:
            proc = self.run_cli("lock", root=root)
        finally:
            link.rmdir()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("symlink-not-allowed", proc.stdout)
        self.assertFalse((root / "skills.lock.json").exists())

    def test_invalid_lock_json_and_schema_exit_2(self):
        self.make_skill(self.root, "alpha")
        lock = self.root / "skills.lock.json"
        cases = (
            "{not json",
            "schema: 1\nskills: []\n",
            json.dumps({"schema": 2, "skills": []}),
            json.dumps({"schema": True, "skills": []}),
            json.dumps({"schema": 1, "skills": [{"name": "alpha"}]}),
            json.dumps({"schema": 1, "skills": []}) + " trailing",
            '{"schema": 1, "schema": 1, "skills": []}',
            '{"schema": 1, "skills": [], "extra": 1}',
        )
        for text in cases:
            with self.subTest(text=text[:40]):
                lock.write_text(text, encoding="utf-8")
                for command in (("verify",), ("status",),
                                 ("approve", "alpha", "--by", "alice"),
                                 ("revoke", "alpha"), ("lock",)):
                    proc = self.run_cli(*command, root=self.root)
                    self.assertEqual(proc.returncode, 2,
                                     (command, proc.stdout, proc.stderr))
                self.assertEqual(lock.read_text(encoding="utf-8"), text)
        lock.unlink()
        self.assertEqual(self.run_cli("verify", root=self.root).returncode, 2)
        self.assertEqual(self.run_cli("status", root=self.root).returncode, 2)

    def test_tampered_tree_hash_is_rejected(self):
        self.make_skill(self.root, "alpha")
        self.assertEqual(self.run_cli("lock", root=self.root).returncode, 0)
        lock_path = self.root / "skills.lock.json"
        document = self.read_lock()
        document["skills"][0]["tree_sha256"] = "0" * 64
        lock_path.write_text(json.dumps(document), encoding="utf-8")
        proc = self.run_cli("verify", root=self.root)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("tree_sha256", proc.stderr)


if __name__ == "__main__":
    unittest.main()
