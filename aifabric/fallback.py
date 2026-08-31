"""Plan executor with per-peer fallback.

Non-streaming calls fall back freely across the ordered target list. Streaming
calls honor a **commit contract**: once a stream has yielded its first chunk we
commit to that target and never switch (a client can't rewind a partial SSE
stream). Peer transport failures are caught so a down peer moves to the next
candidate; genuine bugs in the translation layer propagate loudly (→ 500) rather
than being swallowed as "peer down".
"""
from __future__ import annotations

import time
import uuid
from typing import Any, AsyncIterator, Dict, List, Tuple

import httpx

from .backends import (Target, cloud_chat, ollama_stream, ollama_typed)
from .errors import BackendError, NoBackendAvailable
from .peers import PeerRegistry

# Transport/back-end failures that warrant falling through to the next candidate.
# Anything else (e.g. a ValueError from a translation bug) should surface as a 500.
RETRYABLE = (httpx.HTTPError, BackendError, OSError)


async def dispatch_chat(target: Target, req: Any, messages: List[Any]) -> Dict[str, Any]:
    if target.kind == "ollama":
        return await ollama_typed(target, req, messages)
    return await cloud_chat(target, req, messages)


async def run_chat(targets: List[Target], req: Any, messages: List[Any],
                   registry: PeerRegistry) -> Tuple[Dict[str, Any], Target]:
    last_err: Exception | None = None
    for target in targets:
        try:
            result = await dispatch_chat(target, req, messages)
            return result, target
        except RETRYABLE as e:
            last_err = e
            if target.kind == "ollama":
                registry.mark_failed(target.node_id or target.node_key)
    raise NoBackendAvailable(str(last_err) if last_err else "no candidates")


# ---------------------------------------------------------- streaming helpers
def _chunk_from_result(result: Dict[str, Any], target: Target) -> Dict[str, Any]:
    """Turn a non-streaming completion into a single chat.completion.chunk so a
    cloud backend (which we don't stream through run_stream) still yields valid
    SSE frames to the client."""
    message = (result.get("choices") or [{}])[0].get("message") or {}
    return {
        "id": result.get("id") or f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion.chunk",
        "created": result.get("created", int(time.time())),
        "model": result.get("model", target.model),
        "choices": [{"index": 0, "delta": message, "finish_reason": result.get("choices", [{}])[0].get("finish_reason", "stop")}],
        "usage": result.get("usage"),
    }


async def run_stream(targets: List[Target], req: Any, messages: List[Any],
                     registry: PeerRegistry) -> AsyncIterator[Tuple[Dict[str, Any], Target]]:
    """Stream from the first target that opens a connection without error.

    Contract: once a chunk is yielded we commit (no mid-stream switch). A target
    may only be skipped if it fails *before* the first chunk is emitted.
    """
    last_err: Exception | None = None
    for target in targets:
        started = False
        try:
            if target.kind != "ollama":
                result = await dispatch_chat(target, req, messages)
                yield _chunk_from_result(result, target), target
                return
            async for chunk in ollama_stream(target, req, messages):
                started = True
                yield chunk, target
            return
        except RETRYABLE as e:
            last_err = e
            if target.kind == "ollama":
                registry.mark_failed(target.node_id or target.node_key)
            if started:
                # Already handed text to the client; can't fall back now.
                raise
            # else: fall through to the next candidate
    raise NoBackendAvailable(str(last_err) if last_err else "no candidates")
