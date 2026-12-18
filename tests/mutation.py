"""Мутации с контролем исходного прогона и отдельным учётом ошибок.

Код 2 — недостоверный прогон (ошибка запуска или исходных тестов).
Код 1 при --strict — есть неубитые мутанты, исключения либо таймауты.

Работает в изолированной копии репозитория (temp), а не в рабочем дереве:
параллельная сессия не увидит мутантов, а обрыв прогона ничего не портит.

Запуск: python tests\\mutation.py [--max N] [--strict] [файл ...]
"""

import argparse
import ast
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGETS = {
    "scripts/index.py": "tests.test_index",
    "tools/claims-check.py": "tests.test_claims_check",
    "tools/checkpoint.py": "tests.test_checkpoint",
    "tools/approval-gate.py": "tests.test_approval_gate",
    "tools/compaction.py": "tests.test_compaction",
}
MUTATIONS = [
    ("==", "!="),
    ("!=", "=="),
    ("<=", ">"),
    (">=", "<"),
    (" < ", " > "),
    (" > ", " < "),
    (" and ", " or "),
    (" or ", " and "),
    ("True", "False"),
    ("False", "True"),
    ("+ 1", "- 1"),
    ("- 1", "+ 1"),
]
SKIP = re.compile(r"^\s*(#|import |from |def |class |@|$)")


def copy_input(work, rel):
    source = ROOT / rel
    if source.resolve(strict=True) != source or not source.is_file():
        raise ValueError(f"mutation: expected a regular file within the checkout: {rel}")
    dest = work / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, dest)


def code_lines(lines):
    """Строки вне многострочных строк (CSS/JS/текст в кавычках не мутируем)."""
    in_triple = None
    for i, line in enumerate(lines):
        if in_triple:
            if in_triple in line:
                in_triple = None
            continue
        for quote in ('"""', "'''"):
            if quote in line and line.count(quote) % 2 == 1:
                in_triple = quote
                break
        if in_triple is None:
            yield i, line


def candidates(lines):
    documentation = set()
    for node in ast.walk(ast.parse("".join(lines))):
        if (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)):
            documentation.update(range(node.lineno - 1, node.end_lineno))
    for i, line in code_lines(lines):
        if i in documentation or SKIP.match(line) or line.strip().startswith("#"):
            continue
        for old, new in MUTATIONS:
            if old in line:
                yield i, old, new
                break


RUNNER = """
import subprocess, sys, unittest

# Cap the test's own subprocess before the suite timeout. Killing only
# unittest would leave an infinite-loop mutant alive in its temp directory.
original = subprocess.run
def bounded_run(*args, **kwargs):
    kwargs["timeout"] = min(kwargs.get("timeout") or 5, 5)
    return original(*args, **kwargs)
subprocess.run = bounded_run

class Result(unittest.TestResult):
    timed_out = False

    def addError(self, test, err):
        super().addError(test, err)
        if issubclass(err[0], subprocess.TimeoutExpired):
            self.timed_out = True
            self.stop()

# A subprocess contract can demonstrate breakage even when importing a
# candidate in the test runner itself would abort discovery.
import pathlib, runpy
boundary = pathlib.Path("tests/test_process_contracts.py")
if boundary.is_file():
    cls = runpy.run_path(str(boundary))["ProcessContracts"]
    method = pathlib.Path(sys.argv[1]).stem
    if hasattr(cls, method):
        probe = Result()
        cls(method).run(probe)
        if probe.timed_out or probe.errors or probe.failures:
            print("PW_TIMEOUT" if probe.timed_out else "PW_ERROR" if probe.errors else "PW_FAIL")
            sys.exit(0)
suite = unittest.defaultTestLoader.discover("tests", pattern=sys.argv[1])
if unittest.defaultTestLoader.errors:
    # Mutating a module entry point can break import before any test runs.
    # This is an error in the candidate, never an assertion kill.
    print("PW_ERROR")
    sys.exit(0)
result = Result()
suite.run(result)
if not result.testsRun or result.skipped or result.unexpectedSuccesses:
    sys.exit(2)
if result.timed_out:
    print("PW_TIMEOUT")
elif result.errors:
    print("PW_ERROR")
else:
    print("PW_FAIL" if result.failures else "PW_PASS")
"""


def run_tests(work, module):
    try:
        result = subprocess.run(
            [sys.executable, "-B", "-c", RUNNER, module.split(".")[-1] + ".py"],
            cwd=work, capture_output=True, timeout=120,
        )
    except subprocess.TimeoutExpired:
        return "timeout"
    if result.returncode != 0:
        return "invalid"
    return {b"PW_FAIL": "fail", b"PW_PASS": "pass", b"PW_TIMEOUT": "timeout",
            b"PW_ERROR": "error"}.get(result.stdout.strip(), "invalid")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--max", type=int, default=25)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("targets", nargs="*")
    args = parser.parse_args()

    if args.max <= 0 or set(args.targets) - TARGETS.keys():
        parser.error("--max must be positive. Targets: " + ", ".join(TARGETS))
    targets = {k: v for k, v in TARGETS.items() if not args.targets or k in args.targets}
    total_killed = total = errors = timeouts = invalid = 0
    with tempfile.TemporaryDirectory(prefix="pw-mutate-") as tmp:
        work = Path(tmp)
        copy_input(work, "tests/test_process_contracts.py")
        if "tools/approval-gate.py" in targets and "tools/checkpoint.py" not in targets:
            copy_input(work, "tools/checkpoint.py")
        for rel, module in targets.items():
            copy_input(work, rel)
            copy_input(work, module.replace(".", "/") + ".py")
            baseline = run_tests(work, module)
            if baseline != "pass":
                print(f"{rel}: baseline {baseline}, run {module} separately")
                return 2
        for rel, module in targets.items():
            path = work / rel
            original = path.read_text(encoding="utf-8")
            lines = original.splitlines(keepends=True)
            found = list(candidates(lines))
            if len(found) > args.max:
                step = len(found) / args.max
                found = [found[int(i * step)] for i in range(args.max)]
            killed, survivors = 0, []
            for i, old, new in found:
                mutated = list(lines)
                mutated[i] = lines[i].replace(old, new, 1)
                path.write_text("".join(mutated), encoding="utf-8")
                status = run_tests(work, module)
                if status == "fail":
                    killed += 1
                elif status == "pass":
                    survivors.append((i + 1, old, new))
                else:
                    errors += status == "error"
                    timeouts += status == "timeout"
                    invalid += status == "invalid"
                    print(f"{rel}:{i + 1} {status} {old!r} -> {new!r}")
                path.write_text(original, encoding="utf-8")
            total_killed += killed
            total += len(found)
            print(f"{rel}: killed {killed}/{len(found)}")
            for line_no, old, new in survivors:
                print(f"  survived: line {line_no}: {old!r} -> {new!r}")
    print(f"runtime errors: {errors}, timeouts: {timeouts}, invalid: {invalid}")
    if not total or invalid:
        print(f"mutation: {total_killed}/{total} killed. No reliable score.")
        return 2
    rate = (total_killed / total * 100) if total else 0
    print(f"mutation: {total_killed}/{total} killed ({rate:.0f}%)")
    return 1 if args.strict and total_killed != total else 0


if __name__ == "__main__":
    sys.exit(main())
