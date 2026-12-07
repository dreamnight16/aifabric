#!/usr/bin/env python3
"""Generic smoke test for a running aifabric gateway.

Usage:
    python scripts/smoke_test.py

The gateway base URL is configurable via the AIFABRIC_BASE_URL environment
variable (default: http://127.0.0.1:4000). An optional AIFABRIC_API_KEY
environment variable is sent as a bearer token when present.

Checks:
    * GET  /health
    * GET  /v1/models
    * POST /v1/chat/completions  (a minimal "ping" completion)

The script exits 0 if all checks pass, 1 otherwise.
"""

import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_BASE_URL = "http://127.0.0.1:4000"
REQUEST_TIMEOUT = float(os.environ.get("AIFABRIC_TIMEOUT", "30"))


def base_url() -> str:
    return os.environ.get("AIFABRIC_BASE_URL", DEFAULT_BASE_URL).rstrip("/")


def api_key() -> str | None:
    key = os.environ.get("AIFABRIC_API_KEY", "").strip()
    return key or None


def _request(method: str, path: str, *, payload=None, headers=None) -> tuple[int, object]:
    """Perform an HTTP request and return (status, parsed_json_or_text)."""
    url = f"{base_url()}{path}"
    data = None
    merged_headers = {"Accept": "application/json"}
    if headers:
        merged_headers.update(headers)

    if api_key():
        merged_headers["Authorization"] = f"Bearer {api_key()}"

    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        merged_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=merged_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            raw = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read()
    except urllib.error.URLError as exc:
        raise SystemExit(f"ERROR: could not reach {url} ({exc})") from exc

    text = raw.decode("utf-8", errors="replace")
    try:
        body = json.loads(text)
    except ValueError:
        body = text
    return status, body


def check_health() -> None:
    status, body = _request("GET", "/health")
    print(f"[health]     status={status} body={_preview(body)}")
    if status >= 500:
        raise AssertionError(f"/health returned {status}")


def check_models() -> None:
    status, body = _request("GET", "/v1/models")
    print(f"[models]     status={status} body={_preview(body)}")
    if status == 401:
        raise AssertionError(
            "/v1/models returned 401 — this gateway requires auth; set "
            "AIFABRIC_API_KEY to the configured gateway.api_key"
        )
    if status != 200:
        raise AssertionError(f"/v1/models expected 200, got {status}")
    if isinstance(body, dict) and "data" in body and body["data"] is None:
        raise AssertionError("/v1/models returned no data")


def check_chat() -> None:
    # "auto" routes by task classification to the node's own default model, so
    # this works without knowing a model id in advance. Sending null would be a
    # pydantic validation error (model: str), so never pass None.
    model = os.environ.get("AIFABRIC_MODEL") or "auto"
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 16,
    }
    status, body = _request("POST", "/v1/chat/completions", payload=payload)
    print(f"[chat]       status={status} body={_preview(body)}")
    if status != 200:
        raise AssertionError(f"/v1/chat/completions expected 200, got {status}")
    if isinstance(body, dict) and "choices" not in body:
        raise AssertionError("chat completion response missing 'choices'")


def _preview(value: object, limit: int = 400) -> str:
    text = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
    text = text.replace("\n", " ")
    if len(text) > limit:
        text = text[:limit] + "...<truncated>"
    return text


def main() -> int:
    failed = False
    checks = [
        ("/health", check_health),
        ("/v1/models", check_models),
        ("/v1/chat/completions", check_chat),
    ]
    for name, fn in checks:
        try:
            fn()
            print(f"PASS  {name}")
        except AssertionError as exc:
            print(f"FAIL  {name}: {exc}")
            failed = True
        except SystemExit as exc:
            print(f"FAIL  {name}: {exc}")
            failed = True

    if failed:
        print(f"SMOKE TEST FAILED against {base_url()}")
        return 1
    print(f"SMOKE TEST PASSED against {base_url()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
