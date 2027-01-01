"""Fetch current model catalogs and keep a local free-only snapshot.

Sources (read-only GET, no API keys):
- models.dev/api.json: global model specs, prices and context limits
- openrouter.ai/api/v1/models: OpenRouter catalog; only zero-price models are kept
- 127.0.0.1:8090/v1/models: local Basalt models and loaded status

Writes state/models/registry.json. No paid API calls are made.
"""
import argparse
import http.client
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

if __package__:
    from . import provider_retry
else:
    import provider_retry

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = Path("state/models/registry.json")
MODELS_DEV_URL = "https://models.dev/api.json"
OPENROUTER_URL = "https://openrouter.ai/api/v1/models"
BASALT_URL = "http://127.0.0.1:8090/v1/models"
USER_AGENT = "hachinosu-model-registry/1"
MAX_RESPONSE = 20_000_000


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_json(url, timeout=30):
    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    })

    def fetch(attempt_timeout):
        try:
            with urllib.request.urlopen(request, timeout=attempt_timeout) as response:
                return response.read(MAX_RESPONSE)
        except urllib.error.HTTPError as error:
            error.close()
            if error.code not in (429, 502, 503, 504):
                raise
            header = error.headers.get("Retry-After") if error.headers is not None else None
            raise provider_retry.RetryableProviderError(error, header) from error
        except (OSError, http.client.IncompleteRead) as error:
            cause = error.reason if isinstance(error, urllib.error.URLError) else error
            if not (isinstance(cause, http.client.IncompleteRead) or
                    provider_retry.is_transient_connection_error(cause)):
                raise
            raise provider_retry.RetryableProviderError(error) from error

    raw = provider_retry.call_with_retry(fetch, timeout)
    if len(raw) >= MAX_RESPONSE:
        raise ValueError("response too large")
    return json.loads(raw.decode("utf-8-sig"))


def _zero(value):
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, (int, float)):
        return value == 0
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return False
        try:
            return float(text) == 0
        except ValueError:
            return False
    return False


def is_free_openrouter(row):
    if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
        return False
    pricing = row.get("pricing") if isinstance(row.get("pricing"), dict) else {}
    if "prompt" not in pricing or "completion" not in pricing:
        return False
    return all(_zero(value) for value in pricing.values())


def parse_models_dev(data):
    if not isinstance(data, dict):
        raise ValueError("invalid models.dev payload")
    models = 0
    for provider in data.values():
        if isinstance(provider, dict) and isinstance(provider.get("models"), dict):
            models += len(provider["models"])
    return {"providers": len(data), "models": models}


def parse_openrouter(data):
    rows = data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ValueError("invalid OpenRouter payload")
    free = sorted({row["id"] for row in rows if is_free_openrouter(row)})
    return {"total": len(rows), "free": free}


def parse_basalt(data):
    rows = data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ValueError("invalid Basalt payload")
    models = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            continue
        status = row.get("status") if isinstance(row.get("status"), dict) else {}
        context = row.get("context_length")
        models.append({
            "id": row["id"],
            "loaded": status.get("value") == "loaded",
            "context": context if isinstance(context, int) and not isinstance(context, bool) else None,
        })
    models.sort(key=lambda row: row["id"])
    return models


def _source(url, parser, fetcher):
    try:
        parsed = parser(fetcher(url))
        return {"status": "ok", "url": url, "error": "", "data": parsed}
    except (OSError, TypeError, ValueError, http.client.HTTPException) as exc:
        return {"status": "unavailable", "url": url, "error": type(exc).__name__, "data": None}


def update_registry(root=ROOT, output=DEFAULT_OUTPUT, fetcher=None,
                     models_dev_url=MODELS_DEV_URL, openrouter_url=OPENROUTER_URL,
                     basalt_url=BASALT_URL):
    root = Path(root)
    output_path = Path(output)
    if not output_path.is_absolute():
        output_path = root / output_path
    if fetcher is None:
        fetcher = fetch_json
    models_dev = _source(models_dev_url, parse_models_dev, fetcher)
    openrouter = _source(openrouter_url, parse_openrouter, fetcher)
    basalt = _source(basalt_url, parse_basalt, fetcher)
    sources = (("models_dev", models_dev), ("openrouter", openrouter), ("basalt", basalt))
    if all(source["status"] != "ok" for _, source in sources):
        details = ", ".join(f"{name}={source['error']}" for name, source in sources)
        raise RuntimeError(f"all model registry sources are unavailable ({details})")
    registry = {
        "schema": 1,
        "fetched_at": now_iso(),
        "policy": {"free_only": True, "paid_calls": 0},
        "sources": {
            "models_dev": {key: value for key, value in models_dev.items() if key != "data"},
            "openrouter": {key: value for key, value in openrouter.items() if key != "data"},
            "basalt": {key: value for key, value in basalt.items() if key != "data"},
        },
        "models_dev": models_dev["data"] or {"providers": 0, "models": 0},
        "openrouter_total": (openrouter["data"] or {}).get("total", 0),
        "openrouter_free": (openrouter["data"] or {}).get("free", []),
        "basalt": basalt["data"] or [],
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_path.with_name(output_path.name + ".tmp")
    temporary.write_text(json.dumps(registry, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(temporary, output_path)
    return registry


def registry_snapshot(root=ROOT):
    result = {"status": "missing", "fetched_at": "—", "models_dev_models": None,
              "openrouter_free": None, "basalt_loaded": []}
    path = Path(root) / "state" / "models" / "registry.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        return result
    except (TypeError, ValueError):
        result["status"] = "invalid"
        return result
    if not isinstance(data, dict):
        result["status"] = "invalid"
        return result
    models_dev = data.get("models_dev") if isinstance(data.get("models_dev"), dict) else {}
    free = data.get("openrouter_free") if isinstance(data.get("openrouter_free"), list) else []
    basalt = data.get("basalt") if isinstance(data.get("basalt"), list) else []
    count = models_dev.get("models")
    result.update({
        "status": "present",
        "fetched_at": str(data.get("fetched_at") or "—"),
        "models_dev_models": count if isinstance(count, int) and not isinstance(count, bool) else None,
        "openrouter_free": len(free),
        "basalt_loaded": [row.get("id") for row in basalt
                           if isinstance(row, dict) and row.get("loaded") and isinstance(row.get("id"), str)],
    })
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    update = sub.add_parser("update")
    update.add_argument("--root", default=".")
    update.add_argument("--output", default=str(DEFAULT_OUTPUT))
    show = sub.add_parser("show")
    show.add_argument("--root", default=".")
    args = parser.parse_args(argv)
    try:
        if args.command == "update":
            result = update_registry(args.root, args.output)
        else:
            result = registry_snapshot(args.root)
    except (OSError, TypeError, ValueError, RuntimeError) as exc:
        print(f"model registry failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
