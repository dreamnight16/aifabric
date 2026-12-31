"""Backend execution + OpenAI-compatible translation.

A `Target` names a concrete place to send a request: a local/remote Ollama
peer, or a cloud provider spoken through an OpenAI-compatible or Anthropic
endpoint. All of them surface as OpenAI ChatCompletion JSON so a router can
present one uniform /v1/chat/completions.

Security notes:
- Every client is created with ``trust_env=False``. A system/enterprise proxy
  (e.g. Clash) otherwise hijacks httpx and tries to proxy tailnet
  (100.64.0.0/10) or loopback calls, which the proxy cannot reach → 502. It also
  stops *any* ambient proxy from seeing your traffic.
- Responses carry no topology markers. The old ``system_fingerprint`` /
  ``node`` / ``backend`` fields leaked which physical node answered — removed.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx

from .errors import BackendError

# Short connect timeout so a down peer fails fast and the router can fall back
# instead of hanging on the connect. Read stays generous for long generations.
HTTP_TIMEOUT = httpx.Timeout(connect=5.0, read=600.0, write=600.0, pool=10.0)


@dataclass
class Target:
    node_id: str = ""  # stable peer UUID; "" for a cloud provider
    node_key: str = ""  # internal label for error text (e.g. "self", "cloud:anthropic")
    node_name: str = ""
    model: str = ""
    kind: str = "ollama"  # "ollama" | "openai" | "anthropic"
    base: str = ""  # http base url
    api_key: str = ""


def build_targets_from_plan(plan: list[dict]) -> list[Target]:
    """Turn routing-plan items into concrete Targets.

    Each plan item is self-describing, so this needs no config lookup: it reads
    the resolved base/model/kind/api_key straight off the item. This is what
    removes the centralized ``settings.nodes`` coupling.
    """
    targets: list[Target] = []
    for item in plan:
        targets.append(
            Target(
                node_id=item.get("node_id", ""),
                node_key=item.get("node_key", item.get("node_id", "")),
                node_name=item.get("node_name", ""),
                model=item["model"],
                kind=item.get("kind", "ollama"),
                base=item.get("base", ""),
                api_key=item.get("api_key", ""),
            )
        )
    return targets


# ------------------------------------------------------------------ helpers
def _new_id(prefix: str = "chatcmpl") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:24]}"


def _clean_messages(messages: list[Any]) -> list[dict[str, Any]]:
    """Reduce our ChatMessage objects to the {role, content} the backends want."""
    out: list[dict[str, Any]] = []
    for m in messages:
        content = m.content
        if isinstance(content, list):
            # Keep OpenAI content parts as-is.
            out.append({"role": m.role, "content": content})
        else:
            out.append({"role": m.role, "content": content if content is not None else ""})
    return out


def _ollama_options(req: Any, extra: dict | None = None) -> dict[str, Any]:
    opts: dict[str, Any] = {}
    if req.temperature is not None:
        opts["temperature"] = req.temperature
    if req.top_p is not None:
        opts["top_p"] = req.top_p
    if req.max_tokens is not None:
        opts["num_predict"] = req.max_tokens
    if req.stop is not None:
        opts["stop"] = req.stop
    if extra:
        opts.update(extra)
    return opts


def _openai_response(
    model: str, message: dict[str, Any], usage: dict[str, int], finish: str = "stop"
) -> dict[str, Any]:
    return {
        "id": _new_id(),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": usage,
    }


def _ollama_to_usage(resp: dict[str, Any]) -> dict[str, int]:
    p = resp.get("prompt_eval_count") or 0
    c = resp.get("eval_count") or 0
    return {"prompt_tokens": int(p), "completion_tokens": int(c), "total_tokens": int(p) + int(c)}


def _ollama_finish(resp: dict[str, Any]) -> str:
    return "length" if resp.get("done_reason") == "length" else "stop"


# ------------------------------------------------------------ Ollama backend
async def _ollama_chat(
    client: httpx.AsyncClient, target: Target, payload: dict[str, Any]
) -> dict[str, Any]:
    try:
        r = await client.post(f"{target.base}/api/chat", json=payload)
    except httpx.HTTPError as e:
        raise BackendError(f"Ollama peer unreachable: {e}", status_code=503) from e
    if r.status_code != 200:
        raise BackendError(f"Ollama upstream HTTP {r.status_code}: {r.text[:300]}")
    return r.json()


def _thinking(msg: dict[str, Any]) -> str:
    # Ollama v0.33.x surfaces the CoT in ``thinking``; some builds use
    # ``reasoning_content``. Handle both.
    return msg.get("thinking") or msg.get("reasoning_content") or ""


def _translate_ollama_msg(msg: dict[str, Any]) -> dict[str, Any]:
    d: dict[str, Any] = {"role": "assistant", "content": msg.get("content") or ""}
    th = _thinking(msg)
    if th:
        d["reasoning_content"] = th
    return d


def _ollama_payload(target: Target, req: Any, messages: list[Any], stream: bool) -> dict[str, Any]:
    payload = {
        "model": target.model,
        "messages": _clean_messages(messages),
        "stream": stream,
        "options": _ollama_options(req),
    }
    # Forward tool definitions (Ollama accepts the OpenAI tool schema).
    if getattr(req, "tools", None):
        payload["tools"] = req.tools
    if getattr(req, "tool_choice", None):
        payload["tool_choice"] = req.tool_choice
    return payload


async def ollama_typed(target: Target, req: Any, messages: list[Any]) -> dict[str, Any]:
    payload = _ollama_payload(target, req, messages, stream=False)
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, trust_env=False) as client:
        resp = await _ollama_chat(client, target, payload)
    message = _translate_ollama_msg(resp.get("message", {}))
    return _openai_response(target.model, message, _ollama_to_usage(resp), _ollama_finish(resp))


async def ollama_stream(
    target: Target, req: Any, messages: list[Any]
) -> AsyncIterator[dict[str, Any]]:
    payload = _ollama_payload(target, req, messages, stream=True)
    stream_id = _new_id()
    _created = int(time.time())
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, trust_env=False) as client:
        try:
            async with client.stream("POST", f"{target.base}/api/chat", json=payload) as r:
                if r.status_code != 200:
                    body = await r.aread()
                    raise BackendError(f"Ollama upstream HTTP {r.status_code}: {body[:300]!s}")
                finish = "stop"
                terminated = False
                usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
                async for line in r.aiter_lines():
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise BackendError("invalid Ollama stream frame") from exc
                    if not isinstance(obj, dict) or obj.get("error"):
                        raise BackendError("Ollama stream reported an error")
                    msg = obj.get("message") or {}
                    if not isinstance(msg, dict):
                        raise BackendError("invalid Ollama message")
                    usage = _ollama_to_usage(obj)
                    terminated = obj.get("done") is True
                    if terminated:
                        finish = _ollama_finish(obj)
                        if not msg.get("content") and not _thinking(msg):
                            break
                    delta: dict[str, Any] = {
                        "role": "assistant",
                        "content": msg.get("content") or "",
                    }
                    th = _thinking(msg)
                    if th:
                        delta["reasoning_content"] = th
                    chunk = {
                        "id": stream_id,
                        "object": "chat.completion.chunk",
                        "created": _created,
                        "model": target.model,
                        "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                    }
                    yield chunk
                    if terminated:
                        break
                if not terminated:
                    raise BackendError("Ollama stream ended before done:true")
                final = {
                    "id": stream_id,
                    "object": "chat.completion.chunk",
                    "created": _created,
                    "model": target.model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                    "usage": usage,
                }
                yield final
        except httpx.HTTPError as e:
            raise BackendError(f"Ollama upstream stream error: {e}", status_code=502) from e


# ------------------------------------------------------------- Cloud backend
async def _openai_compat_chat(target: Target, req: Any, messages: list[Any]) -> dict[str, Any]:
    payload = {
        "model": target.model,
        "messages": _clean_messages(messages),
        "temperature": req.temperature if req.temperature is not None else 0.7,
        "max_tokens": req.max_tokens or 4096,
        "stream": False,
    }
    if req.top_p is not None:
        payload["top_p"] = req.top_p
    if req.stop is not None:
        payload["stop"] = req.stop
    if getattr(req, "tools", None):
        payload["tools"] = req.tools
    if getattr(req, "tool_choice", None):
        payload["tool_choice"] = req.tool_choice
    headers = {"Authorization": f"Bearer {target.api_key}"}
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, trust_env=False) as client:
        try:
            r = await client.post(f"{target.base}/chat/completions", json=payload, headers=headers)
        except httpx.HTTPError as e:
            raise BackendError(f"Cloud upstream unreachable: {e}", status_code=502) from e
        if r.status_code != 200:
            raise BackendError(f"Cloud upstream HTTP {r.status_code}: {r.text[:300]}")
        return r.json()


def _translate_openai_resp(resp: dict[str, Any]) -> dict[str, Any]:
    choices = resp.get("choices") or []
    usage = resp.get("usage") or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    return {
        "id": resp.get("id") or _new_id(),
        "object": "chat.completion",
        "created": resp.get("created", int(time.time())),
        "model": resp.get("model", ""),
        "choices": choices,
        "usage": usage,
    }


async def _anthropic_chat(target: Target, req: Any, messages: list[Any]) -> dict[str, Any]:
    system_parts = [
        m.content for m in messages if m.role == "system" and isinstance(m.content, str)
    ]
    system = system_parts[-1] if system_parts else ""
    anthropic_msgs = [
        {"role": m.role, "content": m.content} for m in messages if m.role in ("user", "assistant")
    ]
    payload = {
        "model": target.model,
        "max_tokens": req.max_tokens or 4096,
        "messages": anthropic_msgs,
        "temperature": req.temperature if req.temperature is not None else 1.0,
    }
    if system:
        payload["system"] = system
    headers = {"x-api-key": target.api_key, "anthropic-version": "2023-06-01"}
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, trust_env=False) as client:
        try:
            r = await client.post(f"{target.base}/v1/messages", json=payload, headers=headers)
        except httpx.HTTPError as e:
            raise BackendError(f"Anthropic unreachable: {e}", status_code=502) from e
        if r.status_code != 200:
            raise BackendError(f"Anthropic HTTP {r.status_code}: {r.text[:300]}")
        data = r.json()
    blocks = data.get("content") or []
    text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
    usage = data.get("usage") or {}
    message = {"role": "assistant", "content": text}
    return _openai_response(
        target.model,
        message,
        {
            "prompt_tokens": usage.get("input_tokens", 0),
            "completion_tokens": usage.get("output_tokens", 0),
            "total_tokens": usage.get("input_tokens", 0) + usage.get("output_tokens", 0),
        },
    )


async def _iter_sse_data(response: httpx.Response) -> AsyncIterator[str]:
    """Yield one SSE event payload at a time.

    The OpenAI and Anthropic streams put one JSON object per event, but SSE
    framing allows a payload to span several `data:` lines. Accumulating until
    the blank separator keeps that legal framing intact.
    """
    data: list[str] = []
    async for line in response.aiter_lines():
        if line == "":
            if data:
                yield "\n".join(data)
                data.clear()
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if field != "data":
            continue
        data.append(value[1:] if value.startswith(" ") else value)
    if data:
        yield "\n".join(data)


def _openai_stream_payload(target: Target, req: Any, messages: list[Any]) -> dict[str, Any]:
    payload = {
        "model": target.model,
        "messages": _clean_messages(messages),
        "temperature": req.temperature if req.temperature is not None else 0.7,
        "max_tokens": req.max_tokens or 4096,
        "stream": True,
    }
    if req.top_p is not None:
        payload["top_p"] = req.top_p
    if req.stop is not None:
        payload["stop"] = req.stop
    if getattr(req, "tools", None):
        payload["tools"] = req.tools
    if getattr(req, "tool_choice", None):
        payload["tool_choice"] = req.tool_choice
    return payload


async def _openai_compat_stream(
    target: Target, req: Any, messages: list[Any]
) -> AsyncIterator[dict[str, Any]]:
    payload = _openai_stream_payload(target, req, messages)
    headers = {"Authorization": f"Bearer {target.api_key}"}
    stream_id = _new_id()
    created = int(time.time())
    saw_chunk = False
    finish_seen = False
    done_seen = False
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, trust_env=False) as client:
        try:
            async with client.stream(
                "POST", f"{target.base}/chat/completions", json=payload, headers=headers
            ) as r:
                if r.status_code != 200:
                    body = await r.aread()
                    raise BackendError(f"Cloud upstream HTTP {r.status_code}: {body[:300]!s}")
                async for data in _iter_sse_data(r):
                    if data.strip() == "[DONE]":
                        done_seen = True
                        break
                    try:
                        obj = json.loads(data)
                    except json.JSONDecodeError as e:
                        raise BackendError(f"Cloud upstream sent malformed SSE data: {e}") from e
                    if "error" in obj:
                        raise BackendError(
                            f"Cloud upstream stream error: {str(obj['error'])[:300]}"
                        )
                    obj.setdefault("id", stream_id)
                    obj.setdefault("object", "chat.completion.chunk")
                    obj.setdefault("created", created)
                    obj.setdefault("model", target.model)
                    saw_chunk = True
                    for choice in obj.get("choices") or []:
                        if choice.get("finish_reason") is not None:
                            finish_seen = True
                    yield obj
        except httpx.HTTPError as e:
            raise BackendError(f"Cloud upstream stream error: {e}", status_code=502) from e
    if not saw_chunk:
        raise BackendError("Cloud upstream stream ended without data")
    if not finish_seen and not done_seen:
        raise BackendError("Cloud upstream stream ended before [DONE] or finish_reason")
    if not finish_seen:
        yield {
            "id": stream_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": target.model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }


def _anthropic_stop_reason(reason: str) -> str:
    return {
        "end_turn": "stop",
        "stop_sequence": "stop",
        "max_tokens": "length",
        "tool_use": "tool_calls",
    }.get(reason or "", "stop")


async def _anthropic_stream(
    target: Target, req: Any, messages: list[Any]
) -> AsyncIterator[dict[str, Any]]:
    system_parts = [
        m.content for m in messages if m.role == "system" and isinstance(m.content, str)
    ]
    system = system_parts[-1] if system_parts else ""
    anthropic_msgs = [
        {"role": m.role, "content": m.content} for m in messages if m.role in ("user", "assistant")
    ]
    payload = {
        "model": target.model,
        "max_tokens": req.max_tokens or 4096,
        "messages": anthropic_msgs,
        "temperature": req.temperature if req.temperature is not None else 1.0,
        "stream": True,
    }
    if system:
        payload["system"] = system
    headers = {"x-api-key": target.api_key, "anthropic-version": "2023-06-01"}
    stream_id = _new_id()
    created = int(time.time())
    finish_reason = "stop"
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    saw_chunk = False
    terminated = False
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, trust_env=False) as client:
        try:
            async with client.stream(
                "POST", f"{target.base}/v1/messages", json=payload, headers=headers
            ) as r:
                if r.status_code != 200:
                    body = await r.aread()
                    raise BackendError(f"Anthropic HTTP {r.status_code}: {body[:300]!s}")
                async for data in _iter_sse_data(r):
                    try:
                        obj = json.loads(data)
                    except json.JSONDecodeError as e:
                        raise BackendError(f"Anthropic sent malformed SSE data: {e}") from e
                    typ = obj.get("type")
                    if typ == "error":
                        raise BackendError(f"Anthropic stream error: {str(obj.get('error'))[:300]}")
                    if typ == "message_start":
                        msg = obj.get("message") or {}
                        u = msg.get("usage") or {}
                        usage["prompt_tokens"] = int(u.get("input_tokens", 0) or 0)
                        usage["total_tokens"] = usage["prompt_tokens"]
                        saw_chunk = True
                        yield {
                            "id": stream_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": target.model,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"role": "assistant", "content": ""},
                                    "finish_reason": None,
                                }
                            ],
                        }
                    elif typ == "content_block_delta":
                        delta = obj.get("delta") or {}
                        if delta.get("type") != "text_delta":
                            continue
                        saw_chunk = True
                        yield {
                            "id": stream_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": target.model,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"content": delta.get("text", "")},
                                    "finish_reason": None,
                                }
                            ],
                        }
                    elif typ == "message_delta":
                        delta = obj.get("delta") or {}
                        finish_reason = _anthropic_stop_reason(delta.get("stop_reason", ""))
                        u = obj.get("usage") or {}
                        usage["completion_tokens"] = int(u.get("output_tokens", 0) or 0)
                        usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
                    elif typ == "message_stop":
                        terminated = True
                        break
        except httpx.HTTPError as e:
            raise BackendError(f"Anthropic stream error: {e}", status_code=502) from e
    if not saw_chunk:
        raise BackendError("Anthropic stream ended without data")
    if not terminated:
        raise BackendError("Anthropic stream ended before message_stop")
    yield {
        "id": stream_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": target.model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
        "usage": usage,
    }


async def cloud_stream(
    target: Target, req: Any, messages: list[Any]
) -> AsyncIterator[dict[str, Any]]:
    if not target.api_key:
        raise BackendError("Cloud backend: missing API key")
    if target.kind == "anthropic":
        async for chunk in _anthropic_stream(target, req, messages):
            yield chunk
        return
    async for chunk in _openai_compat_stream(target, req, messages):
        yield chunk


async def cloud_chat(target: Target, req: Any, messages: list[Any]) -> dict[str, Any]:
    if not target.api_key:
        raise BackendError("Cloud backend: missing API key")
    if target.kind == "anthropic":
        return await _anthropic_chat(target, req, messages)
    return _translate_openai_resp(await _openai_compat_chat(target, req, messages))
