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
from dataclasses import dataclass
from typing import Any, AsyncIterator, Dict, List, Optional

import httpx

from .errors import BackendError

# Short connect timeout so a down peer fails fast and the router can fall back
# instead of hanging on the connect. Read stays generous for long generations.
HTTP_TIMEOUT = httpx.Timeout(connect=5.0, read=600.0, write=600.0, pool=10.0)


@dataclass
class Target:
    node_id: str = ""         # stable peer UUID; "" for a cloud provider
    node_key: str = ""        # internal label for error text (e.g. "self", "cloud:anthropic")
    node_name: str = ""
    model: str = ""
    kind: str = "ollama"      # "ollama" | "openai" | "anthropic"
    base: str = ""            # http base url
    api_key: str = ""


def build_targets_from_plan(plan: List[Dict]) -> List[Target]:
    """Turn routing-plan items into concrete Targets.

    Each plan item is self-describing, so this needs no config lookup: it reads
    the resolved base/model/kind/api_key straight off the item. This is what
    removes the centralized ``settings.nodes`` coupling.
    """
    targets: List[Target] = []
    for item in plan:
        targets.append(Target(
            node_id=item.get("node_id", ""),
            node_key=item.get("node_key", item.get("node_id", "")),
            node_name=item.get("node_name", ""),
            model=item["model"],
            kind=item.get("kind", "ollama"),
            base=item.get("base", ""),
            api_key=item.get("api_key", ""),
        ))
    return targets


# ------------------------------------------------------------------ helpers
def _new_id(prefix: str = "chatcmpl") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:24]}"


def _clean_messages(messages: List[Any]) -> List[Dict[str, Any]]:
    """Reduce our ChatMessage objects to the {role, content} the backends want."""
    out: List[Dict[str, Any]] = []
    for m in messages:
        content = m.content
        if isinstance(content, list):
            # Keep OpenAI content parts as-is.
            out.append({"role": m.role, "content": content})
        else:
            out.append({"role": m.role, "content": content if content is not None else ""})
    return out


def _ollama_options(req: Any, extra: Optional[dict] = None) -> Dict[str, Any]:
    opts: Dict[str, Any] = {}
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


def _openai_response(model: str, message: Dict[str, Any],
                     usage: Dict[str, int], finish: str = "stop") -> Dict[str, Any]:
    return {
        "id": _new_id(),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": usage,
    }


def _ollama_to_usage(resp: Dict[str, Any]) -> Dict[str, int]:
    p = resp.get("prompt_eval_count") or 0
    c = resp.get("eval_count") or 0
    return {"prompt_tokens": int(p), "completion_tokens": int(c), "total_tokens": int(p) + int(c)}


# ------------------------------------------------------------ Ollama backend
async def _ollama_chat(client: httpx.AsyncClient, target: Target, payload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        r = await client.post(f"{target.base}/api/chat", json=payload)
    except httpx.HTTPError as e:
        raise BackendError(f"Ollama peer unreachable: {e}", status_code=503)
    if r.status_code != 200:
        raise BackendError(f"Ollama upstream HTTP {r.status_code}: {r.text[:300]}")
    return r.json()


def _thinking(msg: Dict[str, Any]) -> str:
    # Ollama v0.33.x surfaces the CoT in ``thinking``; some builds use
    # ``reasoning_content``. Handle both.
    return msg.get("thinking") or msg.get("reasoning_content") or ""


def _translate_ollama_msg(msg: Dict[str, Any]) -> Dict[str, Any]:
    d: Dict[str, Any] = {"role": "assistant", "content": msg.get("content") or ""}
    th = _thinking(msg)
    if th:
        d["reasoning_content"] = th
    return d


def _ollama_payload(target: Target, req: Any, messages: List[Any], stream: bool) -> Dict[str, Any]:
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


async def ollama_typed(target: Target, req: Any, messages: List[Any]) -> Dict[str, Any]:
    payload = _ollama_payload(target, req, messages, stream=False)
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, trust_env=False) as client:
        resp = await _ollama_chat(client, target, payload)
    message = _translate_ollama_msg(resp.get("message", {}))
    return _openai_response(target.model, message, _ollama_to_usage(resp))


async def ollama_stream(target: Target, req: Any, messages: List[Any]) -> AsyncIterator[Dict[str, Any]]:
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
                usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
                async for line in r.aiter_lines():
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    msg = obj.get("message") or {}
                    usage = _ollama_to_usage(obj)
                    if obj.get("done"):
                        finish = "stop"
                        break
                    delta: Dict[str, Any] = {"role": "assistant", "content": msg.get("content") or ""}
                    th = _thinking(msg)
                    if th:
                        delta["reasoning_content"] = th
                    chunk = {
                        "id": stream_id, "object": "chat.completion.chunk",
                        "created": _created, "model": target.model,
                        "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                    }
                    yield chunk
                final = {
                    "id": stream_id, "object": "chat.completion.chunk",
                    "created": _created, "model": target.model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                    "usage": usage,
                }
                yield final
        except httpx.HTTPError as e:
            raise BackendError(f"Ollama upstream stream error: {e}", status_code=502)


# ------------------------------------------------------------- Cloud backend
async def _openai_compat_chat(target: Target, req: Any, messages: List[Any]) -> Dict[str, Any]:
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
            raise BackendError(f"Cloud upstream unreachable: {e}", status_code=502)
        if r.status_code != 200:
            raise BackendError(f"Cloud upstream HTTP {r.status_code}: {r.text[:300]}")
        return r.json()


def _translate_openai_resp(resp: Dict[str, Any]) -> Dict[str, Any]:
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


async def _anthropic_chat(target: Target, req: Any, messages: List[Any]) -> Dict[str, Any]:
    system_parts = [m.content for m in messages if m.role == "system" and isinstance(m.content, str)]
    system = system_parts[-1] if system_parts else ""
    anthropic_msgs = [
        {"role": m.role, "content": m.content}
        for m in messages
        if m.role in ("user", "assistant")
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
            raise BackendError(f"Anthropic unreachable: {e}", status_code=502)
        if r.status_code != 200:
            raise BackendError(f"Anthropic HTTP {r.status_code}: {r.text[:300]}")
        data = r.json()
    blocks = data.get("content") or []
    text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
    usage = data.get("usage") or {}
    message = {"role": "assistant", "content": text}
    return _openai_response(target.model, message, {
        "prompt_tokens": usage.get("input_tokens", 0),
        "completion_tokens": usage.get("output_tokens", 0),
        "total_tokens": usage.get("input_tokens", 0) + usage.get("output_tokens", 0),
    })


async def cloud_chat(target: Target, req: Any, messages: List[Any]) -> Dict[str, Any]:
    if not target.api_key:
        raise BackendError("Cloud backend: missing API key")
    if target.kind == "anthropic":
        return await _anthropic_chat(target, req, messages)
    return _translate_openai_resp(await _openai_compat_chat(target, req, messages))
