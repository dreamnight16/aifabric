"""FastAPI application factory for a single aifabric node.

A node is a symmetric peer: it serves local inference, advertises its GPU
state, routes a request to itself or any available peer, fails over then to the
origin's cloud, and terminates requests anywhere. Every node builds the same
``create_app(settings)``.

Endpoints (OpenAI-compatible where it matters):
  POST /v1/chat/completions   — routed by task type + GPU state + peer health
  POST /v1/completions        — thin text-completion passthrough to Ollama
  GET  /v1/models             — models + routing aliases
  GET  /v1/peers              — safe peer list (cluster-key gated)
  POST /v1/announce           — peer gossip admission (cluster-key gated)
  GET  /health, /status       — liveness / peer telemetry
  GET  /v1/metrics            — JSON gauges for monitoring

Security: binds to 127.0.0.1 by default. Binding to a network / tailnet
interface REQUIRES an api_key (resolved from config or the AIFABRIC_API_KEY
env). Peers must present the ``cluster_key`` to announce themselves or read
``/v1/peers``. Responses carry no topology markers.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import ValidationError
from starlette.types import ASGIApp, Receive, Scope, Send

from .admission import AdmissionController
from .backends import HTTP_TIMEOUT
from .classify import classify
from .common import LOCAL_HOSTS
from .config import Settings
from .errors import (
    AuthenticationRequired,
    BackendError,
    GatewayError,
    NoBackendAvailable,
    QueueTimeout,
    ServerBusy,
)
from .fallback import run_chat, run_stream
from .gpu import LocalGpuMonitor, local_gpu_threshold
from .peers import PeerRegistry
from .routing import build_targets, finalize_plan
from .schemas import ChatCompletionRequest, CompletionRequest

log = logging.getLogger("aifabric")

# Reject oversized request bodies up front (413). An attacker shouldn't be able
# to stream a multi-hundred-MB body into our router and exhaust RAM/CPU before
# auth even runs.
MAX_REQUEST_BODY_BYTES = 8 * 1024 * 1024


# ------------------------------------------------------------------ helpers
class _BodyTooLarge(Exception):
    pass


class _BodyLimitMiddleware:
    """Enforce MAX_REQUEST_BODY_BYTES even when the client omits Content-Length.

    Content-Length is only a hint: a chunked request can exceed it or leave the
    header out. Counting bytes at the ASGI receive boundary is the only place
    that catches both cases before the JSON parser builds a full object.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    @staticmethod
    async def _reject(send: Send) -> None:
        body = json.dumps(
            {
                "error": {
                    "message": "request body too large",
                    "type": "request_too_large",
                    "code": "request_too_large",
                }
            }
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        declared = headers.get(b"content-length", b"")
        if declared.isdigit() and int(declared) > MAX_REQUEST_BODY_BYTES:
            await self._reject(send)
            return

        received = 0
        response_started = False
        replaced = False

        async def limited_receive() -> dict:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_REQUEST_BODY_BYTES:
                    # FastAPI converts exceptions raised while parsing the body
                    # into a generic 400. Record the real cause so the response
                    # can be replaced with 413 instead.
                    scope["aifabric.body_too_large"] = True
                    raise _BodyTooLarge
            return message

        async def tracked_send(message: dict) -> None:
            nonlocal response_started, replaced
            if message["type"] == "http.response.start":
                if scope.get("aifabric.body_too_large"):
                    replaced = True
                    await self._reject(send)
                    return
                response_started = True
            if replaced:
                return
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except _BodyTooLarge:
            if response_started or replaced:
                raise
            await self._reject(send)


def _check_auth(settings: Settings, request: Request) -> None:
    expected = settings.gateway.resolved_api_key()
    if not expected:
        return
    token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if not hmac.compare_digest(token, expected):
        raise AuthenticationRequired()


async def _sse_stream(request: Request | None, targets, req, messages, registry, counter):
    """Serialize chunks to SSE, stopping when the client has gone away.

    The upstream generator is closed in the finally block so an aborted
    downstream connection does not leave an httpx stream (and its socket) open.
    """
    stream = run_stream(targets, req, messages, registry)
    try:
        async for chunk, _target in stream:
            # A caller with a dedicated disconnect listener passes None to
            # avoid racing it for the same ASGI receive channel.
            if request is not None and await request.is_disconnected():
                return
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"
    except GatewayError as e:
        counter["errors"] += 1
        err = {"error": {"message": e.message, "type": e.code, "code": e.code}}
        yield f"data: {json.dumps(err, ensure_ascii=False)}\n\n"
        return
    finally:
        await stream.aclose()


class _InferenceResponse(Response):
    """Own the slot and the disconnect listener from admission to the last byte."""

    def __init__(
        self,
        admission: AdmissionController,
        counter: dict[str, int],
        dispatch: Callable[[bool], Awaitable[Response]],
    ) -> None:
        super().__init__()
        self.admission = admission
        self.counter = counter
        self.dispatch = dispatch

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # FastAPI has already parsed the body. One reader covers the queue,
        # upstream I/O and a stalled stream, even before its first byte.
        async def disconnected() -> None:
            while (await receive())["type"] != "http.disconnect":
                pass

        watcher = asyncio.create_task(disconnected())

        async def serve() -> None:
            if watcher.done():
                return
            try:
                lease = await self.admission.acquire()
            except (ServerBusy, QueueTimeout):
                self.counter["errors"] += 1
                raise
            try:
                if watcher.done():
                    return
                response = await self.dispatch(lease.waited)
                if isinstance(response, StreamingResponse):
                    # Calling the full response would install a second receive
                    # consumer on ASGI < 2.4. Close even if send is interrupted.
                    async with contextlib.aclosing(response.body_iterator):
                        await response.stream_response(send)
                else:
                    await response(scope, receive, send)
            finally:
                lease.release()

        work = asyncio.create_task(serve())
        try:
            await asyncio.wait((watcher, work), return_when=asyncio.FIRST_COMPLETED)
        finally:
            watcher.cancel()
            work.cancel()
            await asyncio.gather(watcher, work, return_exceptions=True)
        for task in (watcher, work):
            if not task.cancelled():
                task.result()


def _check_cluster(settings: Settings, request: Request, body: dict | None = None) -> None:
    """Peers must present the cluster_key to announce or read the peer list."""
    expected = settings.self.cluster_key
    if not expected:
        # No cluster key configured → gossip is disabled; refuse announce/peers.
        raise AuthenticationRequired("cluster_key not configured")
    supplied = request.headers.get("x-cluster-key", "")
    if not supplied and body:
        supplied = body.get("cluster_key", "")
    if not hmac.compare_digest(supplied, expected):
        raise AuthenticationRequired()


def _extract_user_text(messages: list[Any]) -> str:
    parts: list[str] = []
    for m in reversed(messages):
        if m.role != "user":
            continue
        content = m.content
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    parts.append(item.get("text", ""))
        if parts:
            break
    return "\n".join(parts)


def _prepend_system(settings: Settings, messages: list[Any]) -> list[Any]:
    """Return a NEW messages list with the configured system prompt prepended."""
    extra = settings.gateway.extra_system_prompt.strip()
    if not extra:
        return messages
    from .schemas import ChatMessage

    out = list(messages)
    if out and out[0].role == "system":
        first = out[0]
        content = first.content
        if isinstance(content, str):
            out[0] = first.model_copy(update={"content": f"{content}\n\n{extra}".strip()})
        else:
            out = [ChatMessage(role="system", content=extra), *out]
        return out
    return [ChatMessage(role="system", content=extra), *out]


def _openai_error(exc: GatewayError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"message": exc.message, "type": exc.code, "code": exc.code}},
    )


class _RateLimiter:
    """Tiny in-memory sliding-window limiter, disabled when per_minute is 0."""

    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self._hits: dict[str, list[float]] = {}

    def allow(self, key: str) -> bool:
        if self.per_minute <= 0:
            return True
        now = time.time()
        window = self._hits.setdefault(key, [])
        cutoff = now - 60.0
        window[:] = [t for t in window if t > cutoff]
        if len(window) >= self.per_minute:
            return False
        window.append(now)
        return True


def create_app(
    settings: Settings,
    registry: PeerRegistry | None = None,
    gpu_monitor: LocalGpuMonitor | None = None,
    maintenance: bool = True,
) -> FastAPI:
    """Build a FastAPI app for one aifabric node. Pure factory — no globals."""
    registry = registry or PeerRegistry(settings)
    gpu_monitor = gpu_monitor or LocalGpuMonitor(local_gpu_threshold(settings))
    limiter = _RateLimiter(settings.routing.rate_per_minute)
    admission = AdmissionController(
        settings.routing.max_inflight,
        settings.routing.max_waiters,
        settings.routing.queue_timeout_s,
    )
    counter = {"requests": 0, "errors": 0}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        host = settings.gateway.bind_host
        if host not in LOCAL_HOSTS and not settings.gateway.resolved_api_key():
            raise RuntimeError(
                f"refusing to bind to {host}: non-loopback bind requires an api_key "
                "(set gateway.api_key or the AIFABRIC_API_KEY env)"
            )
        task = None
        if maintenance:
            task = asyncio.create_task(_maintenance(settings, registry, gpu_monitor))
        log.info(
            "aifabric node up — self=%s bind=%s:%s peers=%s",
            registry.self_id,
            host,
            settings.gateway.port,
            len(settings.peers),
        )
        try:
            yield
        finally:
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    app = FastAPI(title="aifabric", version="0.1.0", lifespan=lifespan)
    # Body limit is inner so a 413 still passes back through CORS and remains
    # readable by a browser client.
    app.add_middleware(_BodyLimitMiddleware)
    if settings.gateway.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.gateway.cors_origins,
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=["*"],
        )

    # ---------------------------------------------------------- maintenance
    async def _maintenance(
        settings: Settings, registry: PeerRegistry, gpu_monitor: LocalGpuMonitor
    ):
        while True:
            await asyncio.sleep(settings.discovery.announce_interval_s)
            try:
                await _refresh_self_gpu(settings, registry, gpu_monitor)
                registry.prune_expired(settings.discovery.peer_ttl_s, time.time())
                await _announce_self(settings, registry)
            except Exception:
                log.exception("maintenance cycle failed")

    async def _refresh_self_gpu(settings, registry, gpu_monitor):
        stat = await gpu_monitor.snapshot()
        if stat:
            registry.update_gpu("self", stat["util"], 100.0 - stat["free_pct"])

    async def _announce_self(settings: Settings, registry: PeerRegistry):
        """Push this node's self-report to seed peers so they discover us.

        In ``static`` mode peers are purely config-driven and no pushing happens.
        Otherwise each seed peer (and any ``broadcast_to`` targets) receives our
        capabilities over ``/v1/announce``. Failures are ignored — a peer will
        find us via seed config, its own announce, or a /metrics probe instead.
        """
        if settings.discovery.mode in ("static", ""):
            return
        sc = registry.self_state().config
        body = {
            "node_id": registry.self_id,
            "name": sc.name,
            "address": sc.address,
            "gateway_port": sc.gateway_port,
            "ollama_port": sc.ollama_port,
            "metrics_port": sc.metrics_port,
            "kind": sc.kind,
            "models": sc.models.model_dump(exclude_none=True),
        }
        # seed peers (PeerConfig) + literal "host:port" broadcast targets
        bases = [p.router_base for p in settings.peers]
        for raw in settings.discovery.broadcast_to:
            if "://" not in raw:
                raw = f"http://{raw}"
            bases.append(raw.rstrip("/"))
        cluster = settings.self.cluster_key
        for base in bases:
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(5.0), trust_env=False) as client:
                    r = await client.post(
                        f"{base}/v1/announce",
                        json=body,
                        headers={"x-cluster-key": cluster} if cluster else {},
                    )
                    if r.status_code not in (200, 401, 403):
                        log.debug("announce -> %s (%s)", base, r.status_code)
            except httpx.HTTPError as e:
                log.debug("announce to %s failed: %s", base, e)

    # ---------------------------------------------------------- base endpoints
    @app.get("/health")
    async def health():
        # Liveness only — never reveal the node_id (topology) unauthenticated.
        return {"status": "ok", "version": "0.1.0"}

    @app.get("/status")
    async def status(request: Request):
        # Full peer snapshot is topology, so it is cluster-key gated, like
        # /v1/peers — not just api-key gated (any client could otherwise map the mesh).
        _check_cluster(settings, request)
        await _refresh_self_gpu(settings, registry, gpu_monitor)
        return {"node_id": registry.self_id, "peers": registry.snapshot()}

    @app.get("/v1/metrics")
    async def metrics(request: Request):
        _check_auth(settings, request)
        stat = await gpu_monitor.snapshot()
        return {
            "gpu_util": stat["util"] if stat else None,
            "vram_free_pct": stat["free_pct"] if stat else None,
            "self_id": registry.self_id,
            "requests_total": counter["requests"],
            "errors_total": counter["errors"],
            "admission": admission.snapshot(),
            "peers": registry.snapshot(),
        }

    @app.get("/v1/peers")
    async def peers_ep(request: Request):
        _check_cluster(settings, request)
        return {"node_id": registry.self_id, "peers": registry.snapshot()}

    @app.post("/v1/announce")
    async def announce(request: Request, body: dict):
        _check_cluster(settings, request, body)
        nid = registry.merge_announce(body, time.time())
        if not nid:
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "message": "malformed announce payload",
                        "type": "invalid_request",
                        "code": "invalid_request",
                    }
                },
            )
        return {"ok": True, "node_id": nid, "self_id": registry.self_id}

    @app.get("/v1/models")
    async def models(request: Request):
        _check_auth(settings, request)
        data = []
        seen = set()
        models_fields = ("default", "general", "simple", "coding", "reasoning", "agent")

        def add(mid: str, owner: str):
            if mid in seen or not mid:
                return
            seen.add(mid)
            data.append(
                {"id": mid, "object": "model", "created": int(time.time()), "owned_by": owner}
            )

        def peer_models(nid: str, cfg):
            for field in models_fields:
                m = getattr(cfg.models, field, "")
                if m:
                    # De-identify peers: a client browsing models must not learn
                    # a peer's hostname (topology), so label it just "self"/"peer".
                    label = "self" if nid == registry.self_id else "peer"
                    add(f"{label}/{field}", label)
                    add(m, label)

        for nid, s in registry._peers.items():
            peer_models(nid, s.config)
        for name in ("auto", "self", "reasoning", "simple"):
            add(name, "gateway")
        for name in settings.cloud.order:
            if name in settings.cloud.providers:
                add(f"cloud:{name}", "cloud")
        return {"object": "list", "data": data}

    # ---------------------------------------------------------- chat endpoints
    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request, body: dict):
        _check_auth(settings, request)
        counter["requests"] += 1
        if not limiter.allow(request.client.host if request.client else "unknown"):
            return JSONResponse(
                status_code=429,
                content={
                    "error": {
                        "message": "rate limit exceeded",
                        "type": "rate_limit",
                        "code": "rate_limit",
                    }
                },
            )

        try:
            req = ChatCompletionRequest(**body)
        except ValidationError as e:
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "message": str(e.errors()),
                        "type": "invalid_request_error",
                        "code": "invalid_request",
                    }
                },
            )
        if not req.messages:
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "message": "messages is required",
                        "type": "invalid_request_error",
                        "code": "invalid_request",
                    }
                },
            )

        messages = _prepend_system(settings, req.messages)
        prompt = _extract_user_text(messages)
        task = classify(prompt, settings.gateway.extra_system_prompt, getattr(req, "task", None))

        prefer = getattr(req, "prefer", None)
        if req.model not in ("auto", "") and prefer is None:
            prefer = req.model

        async def route():
            self_busy = await gpu_monitor.is_busy()
            plan = finalize_plan(task, settings, registry, prefer=prefer, self_busy=self_busy)
            if not plan:
                raise NoBackendAvailable("no targets configured")
            limit = settings.routing.max_attempts
            return build_targets(plan[:limit] if limit > 0 else plan)

        initial = await route()

        async def dispatch(waited: bool) -> Response:
            # A peer can enter backoff while this request waits in the FIFO.
            # Rebuild before applying max_attempts, preserving the original hint.
            targets = await route() if waited else initial
            log.info("task=%s plan=%s", task.value, [(t.node_key, t.model) for t in targets])
            if req.stream:
                return StreamingResponse(
                    _sse_stream(None, targets, req, messages, registry, counter),
                    media_type="text/event-stream",
                )
            try:
                result, _target = await run_chat(targets, req, messages, registry)
            except NoBackendAvailable as e:
                counter["errors"] += 1
                return _openai_error(e)
            return JSONResponse(result)

        return _InferenceResponse(admission, counter, dispatch)

    @app.post("/v1/completions")
    async def completions(request: Request, body: dict):
        _check_auth(settings, request)
        try:
            req = CompletionRequest(**body)
        except ValidationError as e:
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "message": str(e.errors()),
                        "type": "invalid_request_error",
                        "code": "invalid_request",
                    }
                },
            )

        # Route to the self node's default model (or an explicit model on self).
        self_cfg = registry.self_state().config
        model = (
            req.model
            if req.model not in ("auto",)
            else (self_cfg.models.default or self_cfg.models.general)
        )
        if not model:
            raise NoBackendAvailable("no local model configured")
        payload = {
            "model": model,
            "prompt": req.prompt,
            "stream": False,
            "options": {"temperature": req.temperature} if req.temperature is not None else {},
        }
        if req.max_tokens:
            payload["options"]["num_predict"] = req.max_tokens

        async def dispatch(_waited: bool) -> Response:
            try:
                async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, trust_env=False) as client:
                    r = await client.post(f"{self_cfg.ollama_base}/api/generate", json=payload)
                if r.status_code != 200:
                    raise BackendError(f"ollama HTTP {r.status_code}: {r.text[:200]}")
                return JSONResponse(r.json())
            except httpx.HTTPError as e:
                return _openai_error(BackendError(str(e), status_code=502))

        return _InferenceResponse(admission, counter, dispatch)

    @app.exception_handler(GatewayError)
    async def gateway_error_handler(request: Request, exc: GatewayError):
        return _openai_error(exc)

    @app.exception_handler(Exception)
    async def generic_handler(request: Request, exc: Exception):
        log.exception("unhandled error: %s", exc)
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "message": "internal server error",
                    "type": "gateway_error",
                    "code": "gateway_error",
                }
            },
        )

    return app
