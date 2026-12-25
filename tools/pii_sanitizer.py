"""pii_sanitizer.py - редактирование PII и секретов до отправки модели и записи в трассы.

Единый источник правил редакции для event_log, compaction и трейсов. Редактируются:
  - пароли/секреты в key=value и JSON ("password": "..."): api_key, access_token,
    refresh_token, client_secret, private_key, password/passwd/pwd, secret,
    authorization, token;
  - Bearer-токены;
  - GitHub-токены (github_pat_, gh[pousr]_);
  - OpenAI/Anthropic-подобные ключи sk-...;
  - email-адреса;
  - имена пользователей в Windows-путях: <диск>:\\Users\\<user>\\ -> <диск>:\\Users\\<redacted>\\;
  - телефоны: 10-15 цифр с разделителями, ведущим + или 11 цифр, начинающихся с 7/8.
  - IPv4-адреса - только при redact_ips=True (CLI --redact-ips): по умолчанию выключено,
    чтобы не ломать версии вида 1.2.3.4 и не перекрашивать локальные адреса.
Счётчики токенов и кэша (tokens_in, tokens_out, cache_read_tokens,
cache_write_tokens и их singular-формы input_token, output_token, token_in,
token_out, cache_read_token, cache_write_token) - не PII и не редактируются.

API:
    sanitize_text(text, redact_ips=False) -> str
    sanitize_data(value, redact_ips=False) -> новая структура (dict/list/tuple/str)
    sanitize_messages(messages, redact_ips=False) -> новый список сообщений
    has_pii(value, redact_ips=False) -> bool

CLI:
    python tools\\pii_sanitizer.py <файл> [--json] [--redact-ips]
    python tools\\pii_sanitizer.py - [--json] [--check] [--redact-ips]
Коды выхода: 0 - успех (или PII не найдено в --check), 1 - --check нашёл PII
(что-то отредактировано), 2 - ошибка ввода, файла или аргументов.
"""

import argparse
import json
import re
import sys
from pathlib import Path

REDACTED = "[REDACTED]"
REDACTED_USER = "<redacted>"

PROTECTED_TOKEN_FIELDS = frozenset({
    "tokens_in", "tokens_out", "cache_read_tokens", "cache_write_tokens",
    "input_token", "output_token", "token_in", "token_out",
    "cache_read_token", "cache_write_token",
})
SENSITIVE_KEYS = frozenset({
    "api_key", "apikey", "token", "secret", "password", "passwd", "pwd",
    "authorization", "private_key", "access_token", "refresh_token",
    "client_secret",
})
SENSITIVE_PARTS = (
    "api_key", "apikey", "token", "secret", "password", "passwd", "pwd",
    "authorization", "private_key",
)

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
GITHUB_PAT_RE = re.compile(r"\bgithub_pat_[A-Za-z0-9_]+")
GITHUB_TOKEN_RE = re.compile(r"\bgh[pousr]_[A-Za-z0-9_]+")
SK_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])sk-[A-Za-z0-9_-]+")
WINDOWS_USER_RE = re.compile(r"(?i)([A-Za-z]:[\\/]+users[\\/]+)([^\\/\r\n\"'<>|:]+)")
INLINE_SECRET_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])([\"']?)("
    r"api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|"
    r"private[_-]?key|password|passwd|pwd|secret|authorization|token"
    r")([\"']?\s*[:=]\s*)(?:(bearer|basic)\s+)?"
    r"(\"[^\"]*\"|'[^']*'|[^\s,;&\"']+)"
)
PHONE_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9_:])(\+?\(?\d[\d \t().-]{7,20}\d)(?![A-Za-z0-9_:])"
)
IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
DATE_LIKE_RE = re.compile(r"^(?:\d{4}[-./]\d{2}[-./]\d{2}|\d{2}[-./]\d{2}[-./]\d{4})")


def is_sensitive_key(key):
    if not isinstance(key, str):
        return False
    lower = key.strip().lower().replace("-", "_")
    if lower in PROTECTED_TOKEN_FIELDS:
        return False
    if lower in SENSITIVE_KEYS:
        return True
    return any(
        lower.startswith(name + "_") or lower.endswith("_" + name)
        for name in SENSITIVE_PARTS
    )


def _replace_inline_secret(match):
    lead, key, sep, scheme, value = match.groups()
    if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
        redacted_value = value[0] + REDACTED + value[0]
    else:
        redacted_value = REDACTED
    prefix = lead + key + sep
    if scheme:
        prefix += scheme + " "
    return prefix + redacted_value


def _looks_like_phone(candidate):
    digits = re.sub(r"\D", "", candidate)
    if not 10 <= len(digits) <= 15:
        return False
    stripped = candidate.strip()
    if DATE_LIKE_RE.match(stripped):
        return False
    if stripped.startswith("+"):
        return True
    if any(ch in stripped for ch in " \t().-"):
        if IPV4_RE.fullmatch(stripped):
            return False
        return True
    return len(digits) == 11 and digits[0] in "78"


def _replace_phone(match):
    candidate = match.group(1)
    if _looks_like_phone(candidate):
        return REDACTED
    return candidate


def _replace_ip(match):
    candidate = match.group(0)
    parts = candidate.split(".")
    if len(parts) == 4 and all(part.isdigit() and 0 <= int(part) <= 255 for part in parts):
        return REDACTED
    return candidate


def sanitize_text(text, redact_ips=False):
    """Redact PII and secrets from text; non-strings are returned unchanged."""
    if not isinstance(text, str):
        return text
    result = INLINE_SECRET_RE.sub(_replace_inline_secret, text)
    result = BEARER_RE.sub("Bearer " + REDACTED, result)
    result = GITHUB_PAT_RE.sub(REDACTED, result)
    result = GITHUB_TOKEN_RE.sub(REDACTED, result)
    result = SK_TOKEN_RE.sub(REDACTED, result)
    result = EMAIL_RE.sub(REDACTED, result)
    result = WINDOWS_USER_RE.sub(
        lambda match: match.group(1) + REDACTED_USER, result)
    result = PHONE_CANDIDATE_RE.sub(_replace_phone, result)
    if redact_ips:
        result = IPV4_RE.sub(_replace_ip, result)
    return result


def sanitize_data(value, redact_ips=False):
    """Recursively redact strings, lists, tuples and dicts without mutating input."""
    if isinstance(value, str):
        return sanitize_text(value, redact_ips=redact_ips)
    if isinstance(value, list):
        return [sanitize_data(item, redact_ips=redact_ips) for item in value]
    if isinstance(value, tuple):
        return tuple(sanitize_data(item, redact_ips=redact_ips) for item in value)
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            clean_key = (sanitize_text(key, redact_ips=redact_ips)
                          if isinstance(key, str) else key)
            if isinstance(clean_key, str) and clean_key in result:
                # Коллизия после редакции (например, два пути с разными
                # юзерами -> один <redacted>): данные не теряем, добавляем
                # различающий суффикс.
                suffix = 2
                while f"{clean_key}#{suffix}" in result:
                    suffix += 1
                clean_key = f"{clean_key}#{suffix}"
            if is_sensitive_key(key):
                result[clean_key] = REDACTED
            else:
                result[clean_key] = sanitize_data(item, redact_ips=redact_ips)
        return result
    return value


def sanitize_messages(messages, redact_ips=False):
    """Return a sanitized copy of chat messages (role/content/tool output)."""
    if not isinstance(messages, list):
        raise ValueError("messages должен быть списком")
    return [sanitize_data(message, redact_ips=redact_ips) for message in messages]


def has_pii(value, redact_ips=False):
    """True if sanitize would change the text or any nested structure contains PII."""
    if isinstance(value, str):
        return sanitize_text(value, redact_ips=redact_ips) != value
    if isinstance(value, (list, tuple)):
        return any(has_pii(item, redact_ips=redact_ips) for item in value)
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and sanitize_text(key, redact_ips=redact_ips) != key:
                return True
            if is_sensitive_key(key):
                return True
            if has_pii(item, redact_ips=redact_ips):
                return True
        return False
    return False


def read_input(source):
    if source == "-":
        return sys.stdin.buffer.read().decode("utf-8-sig")
    path = Path(source)
    if not path.is_file():
        raise FileNotFoundError(f"файл не найден: {source}")
    return path.read_bytes().decode("utf-8-sig")


def main(argv=None):
    argv = sys.argv if argv is None else list(argv)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("source", help="файл или - для stdin")
    parser.add_argument("--json", action="store_true", help="вывод JSON-отчётом")
    parser.add_argument("--check", action="store_true",
                        help="не печатать текст; exit 1, если что-то отредактировано")
    parser.add_argument("--redact-ips", action="store_true",
                        help="редактировать IPv4-адреса (по умолчанию выключено)")
    if len(argv) <= 1:
        parser.print_help(sys.stderr)
        return 2
    args = parser.parse_args(argv[1:])
    try:
        original = read_input(args.source)
    except (OSError, UnicodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    sanitized = sanitize_text(original, redact_ips=args.redact_ips)
    changed = sanitized != original
    if args.check:
        if args.json:
            print(json.dumps({"source": args.source, "changed": changed,
                               "has_pii": changed}, ensure_ascii=False))
        else:
            print("PII found" if changed else "clean")
        return 1 if changed else 0
    if args.json:
        print(json.dumps({"source": args.source, "changed": changed,
                           "has_pii": changed, "text": sanitized}, ensure_ascii=False))
    else:
        sys.stdout.write(sanitized)
    return 0


if __name__ == "__main__":
    sys.exit(main())
