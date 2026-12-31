import contextlib
import hashlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("manifest_check", ROOT / "tools" / "manifest-check.py")
manifest_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(manifest_check)


class ManifestCheckTests(unittest.TestCase):
    def test_matching_changed_and_missing_files(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "a.txt").write_bytes(b"a\n")
            digest = hashlib.sha256(b"a\n").hexdigest()
            manifest = root / "manifest.sha256"
            manifest.write_text(f"{digest}  a.txt\n", encoding="ascii")
            self.assertEqual(manifest_check.check(root, manifest), (1, []))
            (root / "a.txt").write_bytes(b"a\r\n")
            self.assertEqual(manifest_check.check(root, manifest), (1, []))
            (root / "b.txt").write_bytes(b"b\n")
            digest_b = hashlib.sha256(b"b\n").hexdigest()
            manifest.write_text(f"{digest}  a.txt\n{digest_b}  b.txt\n", encoding="ascii")
            self.assertEqual(manifest_check.check(root, manifest), (2, []))
            (root / "a.txt").write_bytes(b"changed\n")
            count, problems = manifest_check.check(root, manifest)
            self.assertEqual(count, 2)
            self.assertEqual(problems, ["hash mismatch: a.txt"])
            (root / "b.txt").unlink()
            count, problems = manifest_check.check(root, manifest)
            self.assertEqual(count, 1)
            self.assertEqual(problems, ["hash mismatch: a.txt", "missing: b.txt"])

    def test_cli_exit_codes_and_manifest_errors(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "a.txt").write_bytes(b"a\n")
            digest = hashlib.sha256(b"a\n").hexdigest()
            manifest = root / "manifest.sha256"
            manifest.write_text(f"{digest}  a.txt\n", encoding="ascii")
            sink = io.StringIO()
            with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                self.assertEqual(manifest_check.main(["--root", str(root),
                                                       "--manifest", str(manifest)]), 0)
                (root / "a.txt").write_bytes(b"b\n")
                self.assertEqual(manifest_check.main(["--root", str(root),
                                                       "--manifest", str(manifest)]), 1)
                manifest.write_text("not-a-manifest-line\n", encoding="ascii")
                self.assertEqual(manifest_check.main(["--root", str(root),
                                                       "--manifest", str(manifest)]), 2)
                self.assertEqual(manifest_check.main(["--root", str(root / "missing"),
                                                       "--manifest", str(manifest)]), 2)


if __name__ == "__main__":
    unittest.main()
