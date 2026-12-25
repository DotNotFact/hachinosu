import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "skill_search.py"
sys.path.insert(0, str(ROOT / "tools"))
import skill_search

REVIEW_DESCRIPTION = (
    "Враждебное ревью готового результата по рубрике с доказательствами. "
    "Использовать перед сдачей диффа, отчёта, плана или UI."
)


class SkillSearchTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def add_skill(self, root, name, description, body=None):
        directory = Path(root) / "skills" / name
        directory.mkdir(parents=True, exist_ok=True)
        lines = ["---", f"name: {name}", f"description: {description}", "---", f"# {name}", ""]
        if body:
            lines.append(body)
        (directory / "SKILL.md").write_text("\n".join(lines), encoding="utf-8")

    def add_raw_skill(self, root, folder, text):
        directory = Path(root) / "skills" / folder
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "SKILL.md").write_text(text, encoding="utf-8")

    def run_cli(self, *args, root=None):
        command = [sys.executable, "-B", "-X", "utf8", str(TOOL), *args]
        if root is not None:
            command.extend(["--root", str(root)])
        return subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8",
            errors="replace", cwd=str(self.root), check=False)

    def make_sample_tree(self, root=None):
        root = Path(root or self.root)
        self.add_skill(root, "review", REVIEW_DESCRIPTION)
        self.add_skill(root, "budget", "Потолки задачи (токены/время/деньги) с резервом до вызова")
        self.add_skill(root, "pdf", "PDF: чтение, создание, извлечение")
        self.add_skill(root, "handoff", "Handoff-заметка для следующей сессии")
        return root

    def test_bm25_ranks_matching_skill_first(self):
        self.make_sample_tree()
        index = skill_search.SkillIndex(self.root)
        self.assertEqual(len(index.documents), 4)
        results = index.search("ревью диффа")
        self.assertEqual(results[0]["skill"], "review")
        self.assertEqual(results[0]["path"], "skills/review/SKILL.md")
        self.assertGreater(results[0]["score"], 0)
        for row in results:
            self.assertEqual(set(row), {"skill", "score", "path"})
        self.assertEqual(index.search("потолки токенов")[0]["skill"], "budget")
        self.assertEqual(index.search("PDF извлечение")[0]["skill"], "pdf")
        self.assertEqual(index.search("handoff сессии")[0]["skill"], "handoff")
        self.assertEqual(index.search("совершенно неизвестноеслово"), [])

    def test_bm25_formula_and_tf_ordering(self):
        self.assertAlmostEqual(
            skill_search.bm25_term_score(1, 1, 4, 2, 2),
            math.log(1 + (4 - 1 + 0.5) / (1 + 0.5)) * 2.5 / (1 + 1.5))
        self.assertEqual(skill_search.bm25_term_score(0, 1, 4, 2, 2), 0.0)
        self.add_skill(self.root, "alpha", "shared shared")
        self.add_skill(self.root, "beta", "shared")
        self.add_skill(self.root, "gamma", "other")
        index = skill_search.SkillIndex(self.root)
        results = index.search("shared", top=5)
        self.assertEqual([row["skill"] for row in results], ["alpha", "beta"])
        self.assertAlmostEqual(results[0]["score"], math.log(1.6) * 5 / (2 + 1.8214285714285714))
        self.assertAlmostEqual(results[1]["score"], math.log(1.6) * 2.5 / (1 + 1.3392857142857144))
        self.assertGreater(results[0]["score"], results[1]["score"])

    def test_russian_tokenization_and_stemming(self):
        self.assertEqual(skill_search.tokenize("Диффа, отчёта и ПЛАНА!"),
                         ["дифф", "отчет", "план"])
        self.assertEqual(skill_search.tokenize("Review the DIFFs, please!"),
                         ["review", "diff", "please"])
        self.assertEqual(skill_search.tokenize("ёжик и"), ["ежик"])
        self.assertEqual(skill_search.stem("ревью"), "ревь")
        self.assertEqual(skill_search.stem("навыки"), "навык")
        self.assertEqual(skill_search.stem("навыков"), "навык")
        self.assertEqual(skill_search.stem("classes"), "class")
        self.assertEqual(skill_search.stem("searches"), "search")
        self.assertEqual(skill_search.stem("reviewing"), "review")
        self.add_skill(self.root, "planner", "Проверка отчёта и плана перед релизом")
        index = skill_search.SkillIndex(self.root)
        self.assertEqual(index.search("отчет")[0]["skill"], "planner")
        self.assertEqual(index.search("планы")[0]["skill"], "planner")

    def test_top_k_and_deterministic_ties(self):
        for name in ("gamma", "alpha", "beta"):
            self.add_skill(self.root, name, "shared keyword")
        index = skill_search.SkillIndex(self.root)
        first = index.search("shared")
        second = index.search("shared")
        self.assertEqual(first, second)
        self.assertEqual([row["skill"] for row in first], ["alpha", "beta", "gamma"])
        self.assertEqual([row["skill"] for row in index.search("shared", top=2)],
                         ["alpha", "beta"])
        proc = self.run_cli("search", "shared", "--top", "2", "--json", root=self.root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["query"], "shared")
        self.assertEqual(payload["top"], 2)
        self.assertEqual([row["skill"] for row in payload["results"]], ["alpha", "beta"])
        repeated = self.run_cli("search", "shared", "--top", "2", "--json", root=self.root)
        self.assertEqual(proc.stdout, repeated.stdout)
        proc = self.run_cli("search", "shared", "--top", "0", root=self.root)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        proc = self.run_cli("search", "", root=self.root)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)

    def test_missing_or_empty_skills_root_exits_2(self):
        with self.assertRaises(ValueError):
            skill_search.SkillIndex(self.root)
        proc = self.run_cli("search", "review", root=self.root)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("skills directory does not exist", proc.stderr)
        self.assertEqual(proc.stdout, "")

        (self.root / "skills").mkdir()
        proc = self.run_cli("search", "review", root=self.root)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("no skills found", proc.stderr)
        with self.assertRaises(ValueError):
            skill_search.SkillIndex(self.root)

        empty_skill = self.root / "skills" / "empty"
        empty_skill.mkdir()
        proc = self.run_cli("search", "review", root=self.root)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)

        file_root = self.root / "file-root"
        file_root.mkdir()
        (file_root / "skills").write_text("not a directory", encoding="utf-8")
        proc = self.run_cli("search", "review", root=file_root)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)

    def test_labeled_recall_metric(self):
        self.make_sample_tree()
        labels = [
            {"query": "ревью диффа", "expected": ["review"]},
            {"query": "потолки токенов", "expected": ["budget"]},
            {"query": "ревью", "expected": ["missing-skill"]},
            {"query": "pdf", "expected": ["pdf", "missing-skill"]},
        ]
        labels_path = self.root / "labels.json"
        labels_path.write_text(json.dumps(labels, ensure_ascii=False), encoding="utf-8")
        proc = self.run_cli("recall", str(labels_path), "--top", "3", "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        metric = json.loads(proc.stdout)
        self.assertEqual(metric["k"], 3)
        self.assertEqual(metric["queries"], 4)
        self.assertAlmostEqual(metric["recall_at_k"], (1 + 1 + 0 + 0.5) / 4)
        per_query = metric["per_query"]
        self.assertEqual([item["recall"] for item in per_query], [1.0, 1.0, 0.0, 0.5])
        self.assertEqual(per_query[2]["expected"], ["missing-skill"])
        self.assertEqual(per_query[2]["hits"], 0)
        self.assertEqual(per_query[2]["found"], ["review"])
        self.assertEqual(per_query[3]["hits"], 1)

        for args in (
            ("--recall", str(labels_path), "--top", "3", "--root", str(self.root)),
            ("search", "любой", "--recall", str(labels_path), "--top", "3",
             "--root", str(self.root)),
        ):
            proc = self.run_cli(*args)
            self.assertEqual(proc.returncode, 0, (args, proc.stdout, proc.stderr))
            self.assertEqual(json.loads(proc.stdout), metric)

        self.add_skill(self.root, "alpha", "shared keyword")
        self.add_skill(self.root, "beta", "shared keyword")
        top_labels = self.root / "top-labels.json"
        top_labels.write_text(json.dumps(
            [{"query": "shared", "expected": ["beta"]}], ensure_ascii=False), encoding="utf-8")
        top1 = json.loads(self.run_cli(
            "recall", str(top_labels), "--top", "1", "--root", str(self.root)).stdout)
        top2 = json.loads(self.run_cli(
            "recall", str(top_labels), "--top", "2", "--root", str(self.root)).stdout)
        self.assertEqual(top1["recall_at_k"], 0.0)
        self.assertEqual(top2["recall_at_k"], 1.0)

    def test_recall_input_errors_exit_2(self):
        self.make_sample_tree()
        proc = self.run_cli("recall", str(self.root / "absent.json"), root=self.root)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("cannot read labeled set", proc.stderr)
        cases = (
            "{not json",
            json.dumps({"query": "pdf", "expected": ["pdf"]}),
            json.dumps([{"query": "", "expected": ["pdf"]}]),
            json.dumps([{"query": "pdf", "expected": []}]),
            json.dumps([{"query": "pdf"}]),
            json.dumps([{"query": "pdf", "expected": "pdf"}]),
        )
        path = self.root / "bad-labels.json"
        for text in cases:
            with self.subTest(text=text[:50]):
                path.write_text(text, encoding="utf-8")
                proc = self.run_cli("recall", str(path), root=self.root)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        path.write_text(json.dumps([{"query": "pdf", "expected": ["pdf"]}]), encoding="utf-8")
        proc = self.run_cli("recall", str(path), "--top", "0", root=self.root)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)

    def test_frontmatter_comments_folded_and_fallback_name(self):
        self.add_raw_skill(
            self.root, "folded",
            "<!-- imported comment -->\n---\nname: folded\ndescription: >\n"
            "  Multi-line description about\n  Kubernetes deployment safety.\n---\n# Body\n")
        self.add_raw_skill(
            self.root, "quoted",
            "---\nname: quoted\ndescription: \"Проверка PDF-документов\"\n---\n")
        self.add_raw_skill(self.root, "plain", "# No frontmatter\nOnly body text.\n")
        index = skill_search.SkillIndex(self.root)
        self.assertEqual(index.search("kubernetes")[0]["skill"], "folded")
        self.assertEqual(index.search("pdf")[0]["skill"], "quoted")
        self.assertEqual(index.search("plain")[0]["skill"], "plain")
        self.assertEqual(index.search("body"), [])

    def test_cli_human_and_json_outputs(self):
        self.make_sample_tree()
        proc = self.run_cli("search", "ревью диффа", "--json", root=self.root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["top"], 5)
        self.assertEqual(payload["results"][0]["skill"], "review")
        self.assertEqual(set(payload["results"][0]), {"skill", "score", "path"})
        proc = self.run_cli("search", "ревью диффа", root=self.root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("review", proc.stdout)
        self.assertIn("skills/review/SKILL.md", proc.stdout)
        proc = self.run_cli("search", "нет такого совпадения", root=self.root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("no matches", proc.stdout)
        proc = self.run_cli("search", "нет такого совпадения", "--json", root=self.root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["results"], [])
        proc = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(TOOL), "--root", str(self.root),
             "search", "ревью диффа", "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(self.root), check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["results"][0]["skill"], "review")

    def test_real_repo_smoke(self):
        self.assertTrue((ROOT / "skills" / "review" / "SKILL.md").is_file())
        proc = self.run_cli("search", "review диффа", "--top", "3", "--json",
                             root=ROOT)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["query"], "review диффа")
        self.assertEqual(payload["top"], 3)
        names = [row["skill"] for row in payload["results"]]
        self.assertIn("review", names)
        review_row = next(row for row in payload["results"] if row["skill"] == "review")
        self.assertEqual(review_row["path"], "skills/review/SKILL.md")
        self.assertGreater(review_row["score"], 0)
        for row in payload["results"]:
            self.assertTrue((ROOT / row["path"]).is_file())
        proc = self.run_cli("search", "review diff", "--top", "3", "--json", root=ROOT)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        english = json.loads(proc.stdout)
        self.assertEqual(english["top"], 3)
        self.assertLessEqual(len(english["results"]), 3)
        scores = [row["score"] for row in english["results"]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        index = skill_search.SkillIndex(ROOT)
        api_hits = index.search("review диффа", top=3)
        self.assertIn("review", [row["skill"] for row in api_hits])


if __name__ == "__main__":
    unittest.main()
