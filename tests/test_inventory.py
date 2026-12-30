import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import inventory

README_LINE = (
    "**Сейчас: {skills} скиллов · {evals} eval-наборов · "
    "{agents} ролей агентов · {rules} правила · {wiki} страницы wiki.** "
    "Всё проверяется локально."
)
HACHI_PS1 = """param([string]$Command = 'help')
switch ($Command.ToLower()) {
    'help' {
        @'
hachi - единый вход Hachinosu
  hachi pack [risks.json]  начать интервью
  hachi new my-store  создать проект
  hachi verify  гейт
'@
        if (Test-Path "$root/scripts/export-kit.py") { '  hachi export <new-folder>  собрать пакет' }
    }
    default { exit 2 }
}
"""
TEST_DEMO = """import unittest


class DemoTest(unittest.TestCase):
    def test_one(self):
        return None

    def test_two(self):
        return None
"""
REGISTRY = """# Реестр

## Реестр (1 скиллов)

| Скилл | Описание | Evals |
|---|---|---|
| `alpha` | Демо | `skills\\alpha\\evals.md` |
"""


def run_cli(*args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = inventory.main(list(args))
    return code, out.getvalue(), err.getvalue()


def build_tree(root, readme_counts=None, readme_text=None, registry_text=REGISTRY):
    counts = {"skills": 1, "evals": 1, "agents": 1, "rules": 1, "wiki": 1}
    if readme_counts:
        counts.update(readme_counts)
    files = {
        "skills/alpha/SKILL.md": "---\nname: alpha\ndescription: demo\n---\n",
        "skills/alpha/evals.md": "### Кейс 1: demo\n**prompt:** x\n",
        "agents/reviewer.md": "# reviewer\n",
        "rules/verification.md": "# verification\n",
        "wiki/harness.md": "# harness\n",
        "domains/README.md": "# domains\n",
        "tests/test_demo.py": TEST_DEMO,
        "tools/hachi.ps1": HACHI_PS1,
        "tools/demo.py": "print('demo')\n",
    }
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    if registry_text is not None:
        (root / "skills" / "README.md").write_text(registry_text, encoding="utf-8")
    if readme_text is None:
        readme_text = README_LINE.format(**counts) + "\n"
    (root / "README.md").write_text(readme_text, encoding="utf-8")
    return counts


class InventoryTests(unittest.TestCase):
    def test_current_repository_is_consistent(self):
        code, out, err = run_cli("--root", str(ROOT), "--json")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["schema"], 1)
        self.assertTrue(report["ok"])
        self.assertEqual(report["mismatches"], [])
        self.assertEqual(report["readme"]["status"], "ok")
        self.assertTrue(report["readme"]["ok"])
        self.assertIn("skills", report["readme"]["expected"])
        for key, value in report["readme"]["expected"].items():
            self.assertEqual(value, report["counts"][key])
        self.assertGreater(report["counts"]["skills"], 0)
        self.assertEqual(report["counts"]["skills"], report["counts"]["evals"])
        self.assertGreater(report["counts"]["domains"], 0)
        self.assertGreater(report["counts"]["hachi_commands"], 0)
        self.assertGreater(report["counts"]["tools"], 0)
        self.assertGreater(report["counts"]["tests"], 0)
        self.assertGreater(report["counts"]["test_methods"], 0)
        self.assertTrue(report["skills_registry"]["checked"])
        self.assertEqual(report["skills_registry"]["status"], "ok")
        self.assertEqual(len(report["items"]["skills"]), report["counts"]["skills"])
        self.assertEqual(report["test_methods"]["total"], report["counts"]["test_methods"])

    def test_temp_tree_json_fields(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            build_tree(root)
            code, out, err = run_cli("--root", str(root), "--json")
            self.assertEqual(code, 0, err)
            report = json.loads(out)
            self.assertEqual(report["counts"], {
                "skills": 1,
                "evals": 1,
                "agents": 1,
                "rules": 1,
                "wiki": 1,
                "domains": 1,
                "hachi_commands": 4,
                "tools": 2,
                "tests": 1,
                "test_methods": 2,
            })
            self.assertEqual(report["items"]["skills"], ["alpha"])
            self.assertEqual(report["items"]["evals"], ["skills/alpha/evals.md"])
            self.assertEqual(report["items"]["agents"], ["agents/reviewer.md"])
            self.assertEqual(report["items"]["rules"], ["rules/verification.md"])
            self.assertEqual(report["items"]["wiki"], ["wiki/harness.md"])
            self.assertEqual(report["items"]["domains"], ["domains/README.md"])
            self.assertEqual(report["items"]["hachi_commands"],
                             ["pack", "new", "verify", "export"])
            self.assertEqual(report["items"]["tools"],
                             ["tools/demo.py", "tools/hachi.ps1"])
            self.assertEqual(report["items"]["tests"], ["tests/test_demo.py"])
            self.assertEqual(report["test_methods"]["by_file"], {"tests/test_demo.py": 2})
            self.assertEqual(report["skills_registry"]["status"], "ok")
            self.assertEqual(report["skills_registry"]["rows"], 1)
            code, out, err = run_cli("--root", str(root))
            self.assertEqual(code, 0, err)
            self.assertIn("inventory: OK", out)
            self.assertIn("skills_registry: ok", out)

    def test_count_mismatch_returns_1(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            build_tree(root, readme_counts={"skills": 2, "wiki": 9})
            code, out, err = run_cli("--root", str(root), "--json")
            self.assertEqual(code, 1, err)
            report = json.loads(out)
            self.assertFalse(report["ok"])
            self.assertEqual(report["readme"]["status"], "mismatch")
            self.assertEqual(report["mismatches"], [
                {"kind": "count", "name": "skills", "readme": 2, "actual": 1},
                {"kind": "count", "name": "wiki", "readme": 9, "actual": 1},
            ])
            code, out, err = run_cli("--root", str(root))
            self.assertEqual(code, 1, err)
            self.assertIn("inventory: mismatch", out)
            self.assertIn("skills: README 2 != actual 1", out)

    def test_missing_readme_line_returns_1(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            build_tree(root, readme_text="# Hachinosu\n\nБез строки счётчиков.\n")
            code, out, err = run_cli("--root", str(root), "--json")
            self.assertEqual(code, 1, err)
            report = json.loads(out)
            self.assertFalse(report["ok"])
            self.assertEqual(report["readme"]["status"], "missing_line")
            self.assertEqual(report["mismatches"][0]["kind"], "readme_counter_line_missing")

    def test_missing_readme_file_returns_1(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            build_tree(root)
            (root / "README.md").unlink()
            code, out, err = run_cli("--root", str(root), "--json")
            self.assertEqual(code, 1, err)
            report = json.loads(out)
            self.assertEqual(report["readme"]["status"], "missing_file")

    def test_missing_root_returns_2(self):
        with tempfile.TemporaryDirectory() as work:
            missing = Path(work) / "does-not-exist"
            code, out, err = run_cli("--root", str(missing), "--json")
            self.assertEqual(code, 2)
            self.assertEqual(out, "")
            self.assertIn("root not found", err)
            root_file = Path(work) / "file.txt"
            root_file.write_text("x", encoding="utf-8")
            code, out, err = run_cli("--root", str(root_file))
            self.assertEqual(code, 2)
            self.assertIn("not a directory", err)

    def test_registry_mismatch_returns_1(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            registry = REGISTRY.replace("`alpha`", "`beta`").replace(
                "skills\\alpha\\evals.md", "skills\\beta\\evals.md")
            build_tree(root, registry_text=registry)
            code, out, err = run_cli("--root", str(root), "--json")
            self.assertEqual(code, 1, err)
            report = json.loads(out)
            self.assertFalse(report["ok"])
            self.assertEqual(report["skills_registry"]["status"], "mismatch")
            self.assertEqual(report["skills_registry"]["missing"], ["alpha"])
            self.assertEqual(report["skills_registry"]["extra"], ["beta"])
            kinds = {item["kind"] for item in report["mismatches"]}
            self.assertEqual(kinds, {"skills_registry_missing", "skills_registry_extra"})

    def test_unparseable_registry_is_reported_as_not_checked(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            build_tree(root, registry_text=None)
            code, out, err = run_cli("--root", str(root), "--json")
            self.assertEqual(code, 0, err)
            report = json.loads(out)
            self.assertTrue(report["ok"])
            self.assertFalse(report["skills_registry"]["checked"])
            self.assertEqual(report["skills_registry"]["status"], "not_checked")
            self.assertIn("not found", report["skills_registry"]["reason"])

    def test_test_method_count_handles_inheritance(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            tests = root / "tests"
            tests.mkdir()
            (tests / "test_chain.py").write_text(
                "import unittest\n\n"
                "class Base(unittest.TestCase):\n"
                "    def test_a(self):\n"
                "        pass\n\n"
                "class Derived(Base):\n"
                "    def test_b(self):\n"
                "        pass\n\n"
                "class Helper:\n"
                "    def test_not_unittest(self):\n"
                "        pass\n",
                encoding="utf-8",
            )
            result = inventory.count_test_methods(root)
            self.assertEqual(result["total"], 2)
            self.assertEqual(result["by_file"], {"tests/test_chain.py": 2})
            self.assertEqual(result["unparsed"], [])

    def test_public_kit_readme_line_is_supported(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            text = "**1 skills · 1 eval sets · 0 specialist roles + worker · 1 rule documents.**\n"
            build_tree(root, readme_text=text)
            code, out, err = run_cli("--root", str(root), "--json")
            self.assertEqual(code, 0, out + err)
            report = json.loads(out)
            self.assertTrue(report["ok"])
            self.assertEqual(report["readme"]["expected"],
                             {"skills": 1, "evals": 1, "agents": 1, "rules": 1})


if __name__ == "__main__":
    unittest.main()
