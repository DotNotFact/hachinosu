"""Contract-first application for small, pure string transforms.

The model can change one return expression only. Check both versions in a
separate interpreter without importing the module. Promotion never runs
worker shell commands, modified tests or arbitrary module-level statements.
"""
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import uuid

# Targets and callable operations are maintained independently of the queue.
TARGETS = {"tools/routing.py": {"norm"}, "tools/skill_text.py": {"normalize", "boundary"},
           "tools/workspace.py": {"normalize_task"}}
METHODS = {"lower", "casefold", "strip", "lstrip", "rstrip", "replace", "removeprefix",
           "removesuffix", "upper", "capitalize"}
TOKEN_PATTERN = r"[а-яёa-z0-9-]+"
RUNNER = """import json,sys,re
s,cases=json.load(sys.stdin)
f=eval(compile(s,'<checked-expression>','eval'),{'__builtins__':{},'re':re})
print(json.dumps([f(x)==y for x,y in cases]))
"""


def digest(data):
    return hashlib.sha256(data).hexdigest()


def expression(text, name):
    tree = ast.parse(text)
    funcs = [x for x in tree.body if isinstance(x, ast.FunctionDef) and x.name == name]
    if len(funcs) != 1:
        raise ValueError("ambiguous function")
    fn = funcs[0]
    if (fn.decorator_list or ast.unparse(fn.args) != "s" or len(fn.body) != 1
            or not isinstance(fn.body[0], ast.Return) or fn.body[0].lineno != fn.end_lineno):
        raise ValueError("expected a single pure return statement")
    node = fn.body[0].value
    if node is None or sum(1 for _ in ast.walk(node)) > 64:
        raise ValueError("expression too large")

    def literal(x):
        return isinstance(x, ast.Constant) and type(x.value) is str and len(x.value) <= 32

    def safe(x):
        if isinstance(x, ast.Name):
            return x.id == "s"
        if not isinstance(x, ast.Call) or x.keywords or not isinstance(x.func, ast.Attribute):
            return False
        obj, op, args = x.func.value, x.func.attr, x.args
        if op == "join" and literal(obj) and obj.value == " " and len(args) == 1:
            inner = args[0]
            if not isinstance(inner, ast.Call) or inner.keywords:
                return False
            if ast.unparse(inner.func) == "re.findall" and len(inner.args) == 2:
                pattern, value = inner.args
                return literal(pattern) and pattern.value == TOKEN_PATTERN and safe(value)
            return (isinstance(inner.func, ast.Attribute) and inner.func.attr == "split"
                    and not inner.args and safe(inner.func.value))
        if op not in METHODS or not safe(obj) or not all(literal(a) for a in args):
            return False
        if op == "replace":
            return len(args) == 2 and 0 < len(args[0].value) and len(args[1].value) <= len(args[0].value)
        if op in {"strip", "lstrip", "rstrip", "removeprefix", "removesuffix"}:
            return len(args) <= 1
        return not args

    if not safe(node):
        raise ValueError("outside pure expression policy")
    return fn.body[0].lineno, ast.unparse(node)


def read_target(root, spec):
    path, name = spec["path"], spec["function"]
    transform = (re.fullmatch(r"tools/transforms/[a-z][a-z0-9_]*\.py", path)
                 and re.fullmatch(r"[a-z][a-z0-9_]*", name))
    if not transform and name not in TARGETS.get(path, set()):
        raise ValueError("target not approved")
    source = root / path
    if source.resolve(strict=True) != source or source.stat().st_nlink != 1 or source.stat().st_size > 128000:
        raise ValueError("indirect or oversized source")
    raw = source.read_bytes()
    if transform:
        tree = ast.parse(raw.decode("utf-8-sig"))
        if not all(isinstance(item, ast.FunctionDef) for item in tree.body):
            raise ValueError("custom transforms must be functions only")
        for item in tree.body:
            expression(raw.decode("utf-8-sig"), item.name)
    return source, raw


def cases(spec):
    training, blind = spec["examples"], spec["holdout"]
    if not all(isinstance(part, list) and 2 <= len(part) <= 50 for part in (training, blind)):
        raise ValueError("both test splits required")
    values = training + blind
    if not all(isinstance(row, list) and len(row) == 2 and
               all(type(v) is str and len(v) <= 256 for v in row) for row in values):
        raise ValueError("invalid test cases")
    if len({x for x, _ in values}) != len(values):
        raise ValueError("overlapping inputs")
    return values


def score(raw, spec):
    _, code = expression(raw.decode("utf-8-sig"), spec["function"])
    if "re.findall" in code and spec["path"] != "tools/routing.py":
        raise ValueError("regex module not available")
    tests = cases(spec)
    with tempfile.TemporaryDirectory() as cwd:
        answer = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", RUNNER],
                                cwd=cwd, input=json.dumps(["lambda s: " + code, tests]).encode(),
                                capture_output=True, timeout=5, check=True)
    scores = json.loads(answer.stdout)
    if len(scores) != len(tests) or any(type(v) is not bool for v in scores):
        raise ValueError("invalid test output")
    return scores


def candidate(raw, spec, answer):
    text = raw.decode("utf-8-sig")
    line, _ = expression(text, spec["function"])
    answer = answer.strip()
    if answer.startswith("return "):
        answer = answer[7:]
    if "\n" in answer or len(answer) > 400:
        raise ValueError("one expression only")
    # Canonicalize first: no source annotations, comments, encodings or new statements.
    stmt = ast.unparse(ast.parse(answer, mode="eval").body)
    lines = text.splitlines(keepends=True)
    old = lines[line - 1]
    if not old.startswith("    return "):
        raise ValueError("unexpected source layout")
    lines[line - 1] = "    return " + stmt + old[len(old.rstrip("\r\n")):]
    result = "".join(lines).encode()
    if raw.startswith(b"\xef\xbb\xbf"):
        result = b"\xef\xbb\xbf" + result
    expression(result.decode("utf-8-sig"), spec["function"])
    return result


def exchange(source, expected, replacement):
    if source.resolve(strict=True) != source or source.stat().st_nlink != 1:
        raise ValueError("indirect target")
    temp = source.with_name("." + source.name + "." + uuid.uuid4().hex + ".tmp")
    with temp.open("xb") as f:
        f.write(replacement)
        f.flush()
        os.fsync(f.fileno())
    temp.chmod(stat.S_IMODE(source.stat().st_mode))
    if source.read_bytes() != expected:
        raise ValueError("source changed, refusing overwrite")
    os.replace(temp, source)


def promote(supervisor, root, spec, original, proposed, record, put):
    source, current = read_target(root, spec)
    baseline = score(original, spec)
    if current != original or all(baseline) or not all(score(proposed, spec)):
        raise ValueError("stale or failed candidate")
    supervisor.check()
    log = dict(spec=spec, before=original.hex(), after=digest(proposed), state="prepared")
    put(record, log)
    supervisor.check()
    exchange(source, original, proposed)
    try:
        supervisor.check()
        actual = source.read_bytes()
        if actual != proposed or not all(score(actual, spec)):
            raise ValueError("post-check failed")
        supervisor.check()
        put(record, {**log, "state": "applied"})
    except BaseException:
        exchange(source, proposed, original)
        put(record, {**log, "state": "reverted"})
        raise


def revert(root, record, get, put):
    log = get(record)
    if log["state"] not in ("prepared", "applied"):
        raise ValueError("no applied version")
    source, current = read_target(root, log["spec"])
    original = bytes.fromhex(log["before"])
    if digest(current) == log["after"]:
        # State files alone cannot authorize arbitrary replacement code.
        _, old_code = expression(original.decode("utf-8-sig"), log["spec"]["function"])
        if candidate(current, log["spec"], old_code) != candidate(original, log["spec"], old_code):
            raise ValueError("rollback affected unrelated code")
        if ast.dump(ast.parse(original.decode("utf-8-sig"))) != ast.dump(ast.parse(
                candidate(current, log["spec"], old_code).decode("utf-8-sig"))):
            raise ValueError("invalid backup")
        exchange(source, current, original)
    elif current != original:
        raise ValueError("target changed after promotion")
    put(record, {**log, "state": "reverted"})


def run(supervisor, root, spec, record, put):
    _, original = read_target(root, spec)
    old = score(original, spec)
    if all(old):
        return "unchanged", len(old), len(old)
    _, expr = expression(original.decode("utf-8-sig"), spec["function"])
    prompt = (f"Fix this Python expression for string s: {expr}\nGoal: {spec['goal']}. "
              f"Input and expected string pairs: {spec['examples']}. "
              "Return exactly ONE expression, no Markdown. Keep existing regex unchanged. "
              "Use only s, existing calls, .lower(), .strip(), .casefold(), .replace() with literals "
              "or ' '.join(s.split()) to collapse whitespace. No new imports or regular expressions.")
    answers = supervisor.group([prompt + " Minimize changes.", prompt + " Preserve existing behavior."])
    options = []
    for answer in answers:
        try:
            proposed = candidate(original, spec, answer)
            if all(score(proposed, spec)):
                options.append(proposed)
        except (ValueError, SyntaxError, subprocess.SubprocessError):
            continue
    if not options:
        supervisor.save(reason="no_passing_candidate")
        return "rejected", sum(old), len(old)
    proposed = min(options, key=len)
    _, new = expression(proposed.decode("utf-8-sig"), spec["function"])
    supervisor.save(state="review")
    result, = supervisor.group([f"Independently review this Python expression for string s. Goal: {spec['goal']}\n"
                                f"Examples (input, expected): {spec['examples']}\nBefore: {expr}\nAfter: {new}\n"
                                "Reply exactly YES if correct and safe, NO otherwise."])
    supervisor.save(review=result if result in ("YES", "NO") else "unknown")
    if result != "YES":
        if result != "NO":
            raise ValueError("unknown review")
        supervisor.save(reason="review_declined")
        put(record, dict(state="rejected", before_expression=expr, proposed_expression=new))
        return "rejected", sum(old), len(old)
    supervisor.save(state="checking")
    promote(supervisor, root, spec, original, proposed, record, put)
    return "applied", sum(old), len(old)
