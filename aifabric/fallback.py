"""Plan executor with per-peer fallback.

Non-streaming calls fall back freely across the ordered target list. Streaming
calls honor a **commit contract**: once a stream has yielded its first chunk we
commit to that target and never switch (a client can't rewind a partial SSE
stream). Peer transport failures are caught so a down peer moves to the next
candidate; genuine bugs in the translation layer propagate loudly (→ 500) rather
than being swallowed as "peer down".
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx

from .backends import Target, cloud_chat, cloud_stream, ollama_stream, ollama_typed
from .errors import BackendError, NoBackendAvailable
from .peers import PeerRegistry

# Transport/back-end failures that warrant falling through to the next candidate.
# Anything else (e.g. a ValueError from a translation bug) should surface as a 500.
RETRYABLE = (httpx.HTTPError, BackendError, OSError)


async def dispatch_chat(target: Target, req: Any, messages: list[Any]) -> dict[str, Any]:
    if target.kind == "ollama":
        return await ollama_typed(target, req, messages)
    return await cloud_chat(target, req, messages)


async def run_chat(
    targets: list[Target], req: Any, messages: list[Any], registry: PeerRegistry
) -> tuple[dict[str, Any], Target]:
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


async def run_stream(
    targets: list[Target], req: Any, messages: list[Any], registry: PeerRegistry
) -> AsyncIterator[tuple[dict[str, Any], Target]]:
    """Stream from the first target that produces a chunk.

    Contract: once a chunk is yielded we commit (no mid-stream switch). A target
    may only be skipped if it fails *before* the first chunk is emitted. Cloud
    providers stream through the same path as Ollama; a fallback to cloud is not
    a single synthetic chunk any more.
    """
    last_err: Exception | None = None
    for target in targets:
        started = False
        try:
            stream = (
                ollama_stream(target, req, messages)
                if target.kind == "ollama"
                else cloud_stream(target, req, messages)
            )
            try:
                async for chunk in stream:
                    started = True
                    yield chunk, target
            finally:
                await stream.aclose()
            if not started:
                raise BackendError("stream ended without any chunk")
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
