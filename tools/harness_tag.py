"""harness_tag.py - архив версий RSI-петли (wiki/rsi.md «Архив версий»).

Правило: принятая версия харнесса помечается git-тегом `harness-v<VERSION>`
(SemVer из файла VERSION), откат - checkout тега.

Поведение:
  - читает VERSION из корня репозитория (по умолчанию - корень этого файла);
  - тег harness-v<VERSION> уже стоит на HEAD - ok (идемпотентно, exit 0);
  - тег стоит на другом коммите - ошибка (exit 1), тег НЕ переносится;
  - тега нет - создаёт annotated tag на HEAD (exit 0);
  - --check: только проверка (тег на HEAD - 0, иначе 1), ничего не создаёт.

CLI:
  python tools/harness_tag.py [--check] [--root REPO] [--message MSG]

Коды выхода: 0 - ok, 1 - конфликт/тег не на HEAD (или отсутствует при --check),
2 - ошибка использования/параметров (нет VERSION, не SemVer, не git-репозиторий).

Git-окружение изолируется: GIT_DIR/GIT_WORK_TREE/GIT_INDEX_FILE/GIT_PREFIX/
GIT_COMMON_DIR/GIT_OBJECT_DIRECTORY убираются из окружения дочернего процесса.
"""
import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
BLOCKED_GIT_ENV = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX",
                   "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"}


def git_env():
    return {key: value for key, value in os.environ.items()
            if key.upper() not in BLOCKED_GIT_ENV}


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        shell=False, check=False, env=git_env(),
    )


def read_version(root):
    path = Path(root) / "VERSION"
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        print(f"VERSION не читается: {type(exc).__name__}: {exc}", file=sys.stderr)
        return None
    version = text.strip()
    if not SEMVER.match(version):
        print(f"VERSION не SemVer (x.y.z): {version!r}", file=sys.stderr)
        return None
    return version


def tag_commit(root, tag):
    """SHA коммита, на который указывает тег (annotated раскатывается), или None."""
    proc = git(root, "rev-list", "-n", "1", f"refs/tags/{tag}")
    if proc.returncode != 0:
        return None
    sha = (proc.stdout or "").strip()
    return sha or None


def head_commit(root):
    proc = git(root, "rev-parse", "--verify", "HEAD")
    if proc.returncode != 0:
        return None
    return (proc.stdout or "").strip() or None


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true",
                        help="только проверить тег на HEAD, не создавать")
    parser.add_argument("--root", default=str(ROOT),
                        help="корень git-репозитория (по умолчанию - корень проекта)")
    parser.add_argument("--message", default=None,
                        help="сообщение annotated tag (по умолчанию "
                             "'harness <version>: accepted checkpoint')")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    if not (root / ".git").exists():
        print(f"не git-репозиторий: {root}", file=sys.stderr)
        return 2
    version = read_version(root)
    if version is None:
        return 2
    tag = f"harness-v{version}"

    head = head_commit(root)
    if head is None:
        print("репозиторий без коммитов: нечего помечать", file=sys.stderr)
        return 2
    existing = tag_commit(root, tag)
    if existing is not None:
        if existing == head:
            print(f"ok: {tag} уже на HEAD {head[:12]}")
            return 0
        if args.check:
            print(f"conflict: {tag} указывает на {existing[:12]}, HEAD {head[:12]}",
                  file=sys.stderr)
            return 1
        print(f"конфликт: тег {tag} уже существует на {existing[:12]}, "
              f"HEAD {head[:12]}. Тег не переносится: подтверди решение "
              f"владельца (переименование/перенос тега - ручное действие).",
              file=sys.stderr)
        return 1
    if args.check:
        print(f"missing: тега {tag} на HEAD нет", file=sys.stderr)
        return 1

    message = args.message or f"harness {version}: accepted checkpoint"
    proc = git(root, "tag", "-a", tag, "-m", message, head)
    if proc.returncode != 0:
        print(f"не удалось создать тег: {(proc.stderr or proc.stdout).strip()}",
              file=sys.stderr)
        return 1
    print(f"создан тег {tag} на HEAD {head[:12]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
