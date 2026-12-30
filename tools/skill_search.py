"""BM25 search over Hachinosu skill metadata (T17).

Indexes skills/<name>/SKILL.md frontmatter only: `name` and `description`
(the folder name is a fallback when frontmatter has no `name`). The SKILL.md
body is intentionally not indexed: curated descriptions are short and
focused, while bodies add noise and length. Frontmatter may be preceded by
comments and may use folded YAML scalars (`description: >` or `>-`).

Tokenization: lowercase, `ё` -> `е`, Unicode word runs, a small Russian and
English stopword list, then a light suffix stemmer for common Russian endings
and English inflections. It is not a full Snowball stemmer.

BM25: k1=1.5, b=0.75, idf = ln(1 + (N - df + 0.5) / (df + 0.5)).
Only documents with a positive score are returned; ties are broken by skill
name and folder ascending, so results are deterministic.
Optional embeddings are not implemented: BM25 needs no model, network or
extra dependency, and the catalog is small.

CLI:
  python tools\\skill_search.py search <query> [--top 5] [--json] [--root DIR]
  python tools\\skill_search.py recall <labeled.json> [--top 5] [--root DIR]
  python tools\\skill_search.py --recall <labeled.json> [--top 5] [--root DIR]
Labeled set: [{"query": "...", "expected": ["skill-a", ...]}]
Recall@k counts hits over expected names for every query; a missing skill is
a zero, not a skipped query.

Exit: 0 ok, 2 input error (missing skills directory, no skills, bad JSON,
bad labeled set, invalid --top).
"""
import argparse
import json
import math
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
K1 = 1.5
B = 0.75
DEFAULT_TOP = 5
WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)
RU_ENDINGS = (
    "иями", "ями", "ами", "ого", "его", "ому", "ему", "ыми", "ими", "ией", "иям", "ием",
    "ий", "ый", "ой", "ых", "их", "ая", "яя", "ое", "ее", "ые", "ие", "ую", "юю",
    "ов", "ев", "ам", "ям", "ах", "ях", "ом", "ем", "ым", "им",
    "а", "я", "о", "е", "ы", "и", "у", "ю", "ь",
)
EN_ENDINGS = ("ches", "shes", "xes", "zes", "ses")
STOPWORDS = frozenset({
    "а", "без", "бы", "в", "во", "вот", "вы", "где", "да", "для", "до", "его", "ее", "если",
    "есть", "еще", "же", "за", "и", "из", "или", "им", "их", "к", "как", "когда", "кто",
    "ли", "мне", "мы", "на", "над", "не", "него", "нее", "нет", "но", "ну", "о", "об", "он",
    "она", "они", "оно", "от", "по", "под", "при", "про", "с", "со", "так", "там", "те",
    "то", "тоже", "только", "тут", "у", "уже", "хотя", "через", "что", "чтобы", "эта",
    "эти", "это", "я",
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in", "is", "it", "of",
    "on", "or", "that", "the", "this", "to", "was", "were", "when", "with",
})


class SearchError(ValueError):
    """Invalid search root, query, labeled set or input file (CLI exit 2)."""


def stem(token):
    """Light suffix stripping for Cyrillic words and common English inflections."""
    if not token:
        return token
    if re.fullmatch(r"[а-я]+", token):
        if len(token) <= 3:
            return token
        for ending in RU_ENDINGS:
            if token.endswith(ending) and len(token) - len(ending) >= 3:
                return token[:-len(ending)]
        return token
    if re.fullmatch(r"[a-z]+", token):
        if len(token) <= 3:
            return token
        if token.endswith("ies") and len(token) > 4:
            return token[:-3] + "y"
        if token.endswith(EN_ENDINGS) and len(token) > 4:
            return token[:-2]
        if token.endswith("ing") and len(token) > 5:
            return token[:-3]
        if token.endswith("ed") and len(token) > 4:
            return token[:-2]
        if token.endswith("s") and not token.endswith("ss") and len(token) > 3:
            return token[:-1]
        return token
    return token


def tokenize(text):
    """Lowercase, normalize ё, split into words, drop stopwords, stem."""
    if not isinstance(text, str):
        return []
    lowered = text.lower().replace("ё", "е")
    tokens = []
    for match in WORD_RE.finditer(lowered):
        word = match.group(0)
        if len(word) < 2 or word in STOPWORDS:
            continue
        tokens.append(stem(word))
    return tokens


def parse_frontmatter(text):
    """Parse the first --- ... --- YAML-like frontmatter block.

    Supports plain scalars, quoted scalars, folded (`>`, `>-`) and literal
    (`|`, `|-`) blocks. Nested mappings other than description are ignored.
    """
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines[:20]) if line.strip() == "---"), None)
    if start is None:
        return {}
    end = next((i for i in range(start + 1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return {}
    data, key, mode = {}, None, None
    for line in lines[start + 1:end]:
        if not line.strip():
            continue
        if line[0] in (" ", "\t"):
            if key is None:
                continue
            if mode == "fold":
                data[key] = (data.get(key, "") + " " + line.strip()).strip()
            elif mode == "literal":
                data[key] = (data.get(key, "") + "\n" + line.strip()).strip("\n")
            elif key == "description":
                data[key] = (data.get(key, "") + " " + line.strip()).strip()
            continue
        key, mode = None, None
        match = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if not match:
            continue
        name, value = match.group(1), match.group(2).strip()
        if value in (">", ">-", "|", "|-"):
            data[name] = ""
            key = name
            mode = "fold" if value.startswith(">") else "literal"
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        data[name] = value
        key = name
        mode = None
    return data


def load_documents(root):
    """Load skill metadata from <root>/skills/*/SKILL.md (frontmatter only)."""
    root = Path(root)
    skills_dir = root / "skills"
    if not skills_dir.is_dir():
        raise SearchError(f"skills directory does not exist: {skills_dir}")
    documents = []
    for entry in sorted(skills_dir.iterdir(), key=lambda path: path.name):
        if not entry.is_dir():
            continue
        skill_md = entry / "SKILL.md"
        if not skill_md.is_file():
            continue
        try:
            text = skill_md.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as exc:
            raise SearchError(f"cannot read {skill_md}: {type(exc).__name__}: {exc}") from exc
        front = parse_frontmatter(text)
        name = str(front.get("name") or entry.name).strip() or entry.name
        description = " ".join(str(front.get("description") or "").split())
        documents.append({
            "skill": name,
            "folder": entry.name,
            "description": description,
            "path": f"skills/{entry.name}/SKILL.md",
            "tokens": tokenize(name) + tokenize(description),
        })
    if not documents:
        raise SearchError(f"no skills found under {skills_dir}")
    return documents


def bm25_term_score(tf, df, doc_count, doc_length, average_length, k1=K1, b=B):
    """Contribution of one term with frequency tf to a document's BM25 score."""
    if tf <= 0:
        return 0.0
    idf = math.log(1 + (doc_count - df + 0.5) / (df + 0.5))
    norm = k1 * (1 - b + b * (doc_length / average_length if average_length else 0.0))
    return idf * (tf * (k1 + 1)) / (tf + norm)


class SkillIndex:
    """BM25 index over skill frontmatter metadata."""

    def __init__(self, root=ROOT):
        self.root = Path(root)
        self.documents = load_documents(self.root)
        self.frequencies = []
        self.lengths = []
        frequencies = Counter()
        for document in self.documents:
            counts = Counter(document["tokens"])
            self.frequencies.append(counts)
            self.lengths.append(len(document["tokens"]))
            for term in counts:
                frequencies[term] += 1
        self.document_frequencies = frequencies
        self.doc_count = len(self.documents)
        self.average_length = sum(self.lengths) / self.doc_count if self.doc_count else 0.0

    def idf(self, term):
        df = self.document_frequencies.get(term, 0)
        return math.log(1 + (self.doc_count - df + 0.5) / (df + 0.5))

    def _score(self, index, query_counts):
        counts = self.frequencies[index]
        length = self.lengths[index]
        total = 0.0
        for term, query_tf in query_counts.items():
            tf = counts.get(term, 0)
            if not tf:
                continue
            df = self.document_frequencies.get(term, 0)
            contribution = bm25_term_score(tf, df, self.doc_count, length, self.average_length)
            total += query_tf * contribution
        return total

    def search(self, query, top=DEFAULT_TOP):
        if isinstance(top, bool) or not isinstance(top, int) or top < 1:
            raise SearchError("--top must be an integer >= 1")
        if not isinstance(query, str) or not query.strip():
            raise SearchError("query must be a non-empty string")
        query_tokens = tokenize(query)
        if not query_tokens:
            return []
        query_counts = Counter(query_tokens)
        scored = []
        for index, document in enumerate(self.documents):
            score = self._score(index, query_counts)
            if score > 0:
                scored.append((score, document))
        scored.sort(key=lambda item: (-item[0], item[1]["skill"], item[1]["folder"]))
        return [
            {"skill": document["skill"], "score": score, "path": document["path"]}
            for score, document in scored[:top]
        ]


def validate_labeled(labeled):
    if not isinstance(labeled, list):
        raise SearchError("labeled set must be a JSON list")
    items = []
    for position, item in enumerate(labeled, 1):
        if not isinstance(item, dict):
            raise SearchError(f"labeled item {position} must be an object")
        query = item.get("query")
        expected = item.get("expected")
        if not isinstance(query, str) or not query.strip():
            raise SearchError(f"labeled item {position}: query must be a non-empty string")
        if (not isinstance(expected, list) or not expected
                or any(not isinstance(name, str) or not name.strip() for name in expected)):
            raise SearchError(
                f"labeled item {position}: expected must be a non-empty list of strings")
        items.append({"query": query.strip(), "expected": [name.strip() for name in expected]})
    return items


def load_labeled(path):
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SearchError(
            f"cannot read labeled set {path}: {type(exc).__name__}: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SearchError(f"invalid labeled JSON: {exc}") from exc
    return data


def evaluate_recall(index, labeled, k=DEFAULT_TOP):
    """Mean recall@k; every expected skill counts, missing ones score zero."""
    if isinstance(k, bool) or not isinstance(k, int) or k < 1:
        raise SearchError("--top must be an integer >= 1")
    items = validate_labeled(labeled)
    per_query = []
    total_recall = 0.0
    for item in items:
        results = index.search(item["query"], k)
        found = [row["skill"] for row in results]
        hits = sum(1 for name in item["expected"] if name in found)
        recall = hits / len(item["expected"])
        total_recall += recall
        per_query.append({
            "query": item["query"],
            "expected": item["expected"],
            "found": found,
            "hits": hits,
            "recall": recall,
        })
    mean = total_recall / len(items) if items else 0.0
    return {
        "k": k,
        "queries": len(items),
        "recall_at_k": mean,
        "per_query": per_query,
    }


def _add_common(parser, suppress=False):
    default = argparse.SUPPRESS if suppress else None
    parser.add_argument("--root", default=default, help="repository root (default: repo root)")


def _resolve_root(args):
    return Path(args.root) if getattr(args, "root", None) else ROOT


def _configure_streams():
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8")
            except (OSError, ValueError) as exc:
                print(f"skill-search: stream reconfigure failed: {type(exc).__name__}: {exc}",
                      file=sys.stderr)


def main(argv=None):
    _configure_streams()
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    _add_common(parser)
    parser.add_argument("--recall", dest="recall_file", default=None)
    parser.add_argument("--top", type=int, default=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command")
    p_search = sub.add_parser("search", help="search skills by BM25 query")
    p_search.add_argument("query", nargs="?")
    p_search.add_argument("--top", type=int, default=argparse.SUPPRESS)
    p_search.add_argument("--json", action="store_true")
    p_search.add_argument("--recall", dest="recall_file", default=argparse.SUPPRESS)
    _add_common(p_search, suppress=True)
    p_recall = sub.add_parser("recall", help="evaluate recall@k on a labeled JSON set")
    p_recall.add_argument("labeled")
    p_recall.add_argument("--top", type=int, default=argparse.SUPPRESS)
    p_recall.add_argument("--json", action="store_true")
    _add_common(p_recall, suppress=True)
    args = parser.parse_args(argv)
    top = getattr(args, "top", DEFAULT_TOP)
    root = _resolve_root(args)
    recall_file = getattr(args, "recall_file", None)
    try:
        if args.command == "recall" or recall_file:
            labeled_path = args.labeled if args.command == "recall" and not recall_file else recall_file
            if not labeled_path:
                raise SearchError("labeled set path is required")
            index = SkillIndex(root)
            metric = evaluate_recall(index, load_labeled(labeled_path), top)
            print(json.dumps(metric, ensure_ascii=False, indent=2))
            return 0
        if args.command == "search":
            if not args.query:
                raise SearchError("query is required")
            index = SkillIndex(root)
            results = index.search(args.query, top)
            if args.json:
                payload = {"query": args.query, "top": top, "results": results}
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                if not results:
                    print("no matches")
                for row in results:
                    print(f"{row['skill']}\t{row['score']:.6f}\t{row['path']}")
            return 0
        raise SearchError("command is required: search or recall")
    except (SearchError, OSError, ValueError) as exc:
        print(f"skill-search failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
