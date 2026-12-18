import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "tools" / "claims-check.py"


class ClaimsCheckTest(unittest.TestCase):
    def test_scoped_roots_and_prefixes(self):
        import runpy
        import contextlib
        import io
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                f = runpy.run_path(str(TOOL))
        except SystemExit:
            self.fail("importing helpers must not run the CLI")
        self.assertTrue(f["ignorable"]("docs/<name>.md"))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.assertFalse(f["exists_any"]("docs/../other", [td]))
            doc = root / "doc.md"
            doc.write_text("custom/file.md", encoding="utf-8")
            library = root / "library"
            (library / "custom").mkdir(parents=True)
            (library / "custom/file.md").touch()
            cmd = [sys.executable, str(TOOL), str(doc), "--prefixes", "custom", "--roots", str(library)]
            found = subprocess.run(cmd, capture_output=True, timeout=5)
            self.assertEqual(found.returncode, 0, found.stderr)
            self.assertIn(b"1", found.stdout)
            doc.write_text("custom/absent.md", encoding="utf-8")
            missing = subprocess.run(cmd, capture_output=True, timeout=5)
            self.assertEqual(missing.returncode, 1)
            self.assertIn(b"custom/absent.md", missing.stdout)
            self.assertFalse(missing.stderr)

    def test_local_maps_and_line_numbers(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "wiki").mkdir()
            (root / "wiki" / "a.md").write_text("one\n", encoding="utf-8")
            doc = root / "doc.md"
            for text in ("wiki/a.md:2", "rules/missing.md", "hooks/absent.ps1"):
                doc.write_text(text, encoding="utf-8")
                self.assertEqual(self.run_tool(doc, [root]).returncode, 1, text)
            doc.write_text("wiki/a.md:1", encoding="utf-8")
            self.assertEqual(self.run_tool(doc, [root]).returncode, 0)

    def run_tool(self, doc, roots):
        return subprocess.run(
            [sys.executable, str(TOOL), str(doc), "--roots", *map(str, roots)],
            capture_output=True,
            text=True,
        )

    def test_existing_path_passes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "docs").mkdir()
            (root / "docs" / "a.md").write_text("x", encoding="utf-8")
            doc = root / "doc.md"
            doc.write_text("см. `docs/a.md`\n", encoding="utf-8")
            result = self.run_tool(doc, [root])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_missing_path_fails(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            doc = root / "doc.md"
            doc.write_text("см. `docs/missing.md`\n", encoding="utf-8")
            result = self.run_tool(doc, [root])
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("docs/missing.md", result.stdout)
            self.assertFalse(result.stderr)

    def test_ignored_segments_are_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            doc = root / "doc.md"
            doc.write_text("см. `docs/node_modules/pkg/readme.md`\n", encoding="utf-8")
            result = self.run_tool(doc, [root])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("проверено 0", result.stdout)

    def test_duplicate_tokens_counted_once(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "docs").mkdir()
            (root / "docs" / "a.md").write_text("x", encoding="utf-8")
            doc = root / "doc.md"
            doc.write_text("`docs/a.md` и ещё раз `docs/a.md`\n", encoding="utf-8")
            result = self.run_tool(doc, [root])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("проверено 1", result.stdout)

    def test_directory_prefix_resolves(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "plans").mkdir()
            (root / "plans" / "02-foo.md").write_text("x", encoding="utf-8")
            doc = root / "doc.md"
            doc.write_text("см. `plans\\02`\n", encoding="utf-8")
            result = self.run_tool(doc, [root])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_placeholder_is_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            doc = root / "doc.md"
            doc.write_text("шаблон: `<тема>.md` и `*.md`\n", encoding="utf-8")
            result = self.run_tool(doc, [root])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
