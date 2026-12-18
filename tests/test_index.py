import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

INDEX = Path(__file__).resolve().parents[1] / "scripts" / "index.py"


class IndexTest(unittest.TestCase):
    def test_reader_opens_only_pinned_folder_first(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "README.md").write_text("# Start", encoding="utf-8")
            (root / "docs").mkdir()
            (root / "docs" / "manual.md").write_text("# Manual", encoding="utf-8")
            out = root / "index.html"
            run = subprocess.run([sys.executable, str(INDEX), str(root), str(out)],
                                 capture_output=True, timeout=5)
            self.assertEqual(run.returncode, 0)
            self.assertTrue(out.is_file())
            html = out.read_text(encoding="utf-8")
            top = '<details class="folder" open><summary>Для начала · 1</summary>'
            other = '<details class="folder"><summary>docs · 1</summary>'
            self.assertIn(top, html)
            self.assertIn(other, html)
            self.assertLess(html.index(top), html.index(other))
            self.assertEqual(html.count('<strong class="pin">'), 1)

    def test_table_body_kept_at_eof(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "README.md").write_text("|Item|Price|\n|---|---|\n|pear|7|\n|fig|9|", encoding="utf-8")
            out = root / "index.html"
            done = subprocess.run([sys.executable, str(INDEX), str(root), str(out)],
                                  capture_output=True, timeout=5)
            self.assertEqual(done.returncode, 0)
            html = out.read_text(encoding="utf-8")
            self.assertIn("<td>pear</td>", html)
            self.assertIn("<td>fig</td>", html)
            self.assertEqual(html.count("<table>"), 1)

    def test_link_detection_for_symlink_and_normal_directory(self):
        import contextlib
        import io
        import runpy
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as td, contextlib.redirect_stdout(io.StringIO()):
            with patch.object(sys, "argv", [str(INDEX), td, str(Path(td) / "index.html")]):
                try:
                    check = runpy.run_path(str(INDEX))["is_link"]
                except (SystemExit, IndexError):
                    self.fail("index entry point aborted")
            with patch("os.path.islink", return_value=True):
                self.assertTrue(check(td))
            with patch("os.lstat", side_effect=AttributeError):
                self.assertFalse(check(td))

    def test_nested_exclusions_and_valid_relative_link(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in ("local", ".private", "target"):
                folder = root / "wiki" / name
                folder.mkdir(parents=True)
                (folder / "test.md").write_text("PRIVATE_CANARY", encoding="utf-8")
            (root / "wiki/start.md").write_text("[safe](page.md)\n", encoding="utf-8")
            subprocess.run([sys.executable, str(INDEX), str(root), str(root / "index.html"),
                            "projects"], check=True, capture_output=True, timeout=5)
            html = (root / "index.html").read_text(encoding="utf-8")
            self.assertNotIn("PRIVATE_CANARY", html)
            self.assertIn('href="page.md"', html)

    def test_workspace_index_excludes_private_data_and_active_links(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in ("local", "state", "inbox", "scratch", "archive", "projects", "Other"):
                (root / name).mkdir()
                (root / name / "hidden.md").write_text("PRIVATE_CANARY", encoding="utf-8")
            (root / "README.md").write_text("[no](javascript:alert)\n", encoding="utf-8")
            subprocess.run([sys.executable, str(INDEX), str(root), str(root / "index.html"),
                            "projects"], check=True, capture_output=True, timeout=15)
            html = (root / "index.html").read_text(encoding="utf-8")
            self.assertNotIn("PRIVATE_CANARY", html)
            self.assertNotIn('href="javascript:', html)

    def test_named_dir_is_excluded(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "wiki").mkdir()
            (root / "wiki" / "keep.md").write_text("# keep\n", encoding="utf-8")
            (root / "projects").mkdir()
            (root / "projects" / "drop.md").write_text("# drop\n", encoding="utf-8")
            out = root / "index.html"
            result = subprocess.run(
                [sys.executable, str(INDEX), str(root), str(out), "projects"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            html = out.read_text(encoding="utf-8")
            self.assertIn("keep.md", html)
            self.assertNotIn("drop.md", html)

    def test_root_arg_wins_over_cwd(self):
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as cwd:
            root = Path(td)
            (root / "a.md").write_text("# a\n", encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(INDEX), str(root)],
                capture_output=True, text=True, cwd=cwd,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((root / "index.html").exists())
            self.assertFalse((Path(cwd) / "index.html").exists())

    def test_markdown_constructs_render(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            doc = root / "a.md"
            doc.write_text(
                "# H\n```\n# not heading\n```\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n"
                "- item\n\n1. one\n\n> quote\n\n---\n\n**bold** `code` [link](https://example.com)\n",
                encoding="utf-8",
            )
            out = root / "index.html"
            result = subprocess.run([sys.executable, str(INDEX), str(root), str(out)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            html = out.read_text(encoding="utf-8")
            self.assertIn("<h1", html)
            self.assertIn("<pre><code># not heading</code></pre>", html)
            self.assertIn("<table>", html)
            self.assertIn("<ul>\n<li>item</li>\n</ul>", html)
            self.assertIn("<ol>\n<li>one</li>\n</ol>", html)
            self.assertIn("<blockquote>quote</blockquote>", html)
            self.assertIn("<hr>", html)
            self.assertIn("<strong>bold</strong>", html)
            self.assertIn("<code>code</code>", html)
            self.assertIn('<a href="https://example.com">link</a>', html)

    def test_output_independent_of_out_location(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "sub").mkdir()
            (root / "sub" / "a.md").write_text("# a\n", encoding="utf-8")
            out1 = root / "i1.html"
            out2 = root / "sub" / "i2.html"
            for out in (out1, out2):
                result = subprocess.run([sys.executable, str(INDEX), str(root), str(out)], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(out1.read_text(encoding="utf-8"), out2.read_text(encoding="utf-8"))

    def test_explicit_out_arg(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.md").write_text("# a\n", encoding="utf-8")
            out = root / "custom.html"
            result = subprocess.run([sys.executable, str(INDEX), str(root), str(out)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(out.exists())
            self.assertFalse((root / "index.html").exists())

    def test_nested_dir_indexed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "sub").mkdir()
            (root / "sub" / "a.md").write_text("# a\n", encoding="utf-8")
            out = root / "index.html"
            result = subprocess.run([sys.executable, str(INDEX), str(root), str(out)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("sub/a.md", out.read_text(encoding="utf-8"))

    def test_paragraph_continuation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.md").write_text("first\nsecond\n", encoding="utf-8")
            out = root / "index.html"
            subprocess.run([sys.executable, str(INDEX), str(root), str(out)], capture_output=True, text=True)
            self.assertIn("<p>first second</p>", out.read_text(encoding="utf-8"))

    def test_toc_and_important(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.md").write_text(
                "# A\n## B\n### C\n#### D\n\n⚠ важное одно\n\n⚠ важное два\n", encoding="utf-8"
            )
            out = root / "index.html"
            subprocess.run([sys.executable, str(INDEX), str(root), str(out)], capture_output=True, text=True)
            html = out.read_text(encoding="utf-8")
            self.assertIn("оглавление (3)", html)
            self.assertIn("важное (2)", html)
            self.assertNotIn("ещё", html)

    def test_without_exclusion_everything_is_indexed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "projects").mkdir()
            (root / "projects" / "drop.md").write_text("# drop\n", encoding="utf-8")
            out = root / "index.html"
            result = subprocess.run(
                [sys.executable, str(INDEX), str(root), str(out)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("drop.md", out.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
