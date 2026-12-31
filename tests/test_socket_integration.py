"""Real-socket integration tests for admission, SSE disconnect, and peer failover.

These tests do not use TestClient, ASGITransport, or a monkeypatched gateway
backend. Each case starts:
  * a real uvicorn gateway on an ephemeral port (port 0), and
  * one or two real uvicorn fake-Ollama upstreams on their own ephemeral ports.

The test client is httpx over TCP, and the upstreams are independent servers.
The fake upstream is still local and deterministic: it is not a real Ollama
process and does not exercise GPU/model behavior. See docs/socket-integration.md
for the boundary between what this proves and what it cannot.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import threading
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from aifabric.app import create_app
from aifabric.config import (
    DiscoveryConfig,
    GatewayConfig,
    Models,
    PeerConfig,
    RoutingConfig,
    Settings,
)


class _FakeGpu:
    async def snapshot(self) -> None:
        return None

    async def is_busy(self) -> bool:
        return False


class UpstreamState:
    """Mutable behavior of one fake upstream. Mutated on its own event loop."""

    def __init__(self) -> None:
        self._release = threading.Event()
        self.unary_disconnected = threading.Event()
        self.requests = 0
        self.active_streams = 0
        self.closed_streams = 0
        self.models: list[str] = []

    def begin(self, model: str) -> None:
        self.requests += 1
        self.models.append(model)

    def release(self) -> None:
        self._release.set()

    def released(self) -> bool:
        return self._release.is_set()

    def snapshot(self) -> dict[str, Any]:
        return {
            "requests": self.requests,
            "active_streams": self.active_streams,
            "closed_streams": self.closed_streams,
            "models": list(self.models),
            "released": self._release.is_set(),
        }


def _ollama_line(model: str, content: str, done: bool = False) -> bytes:
    payload: dict[str, Any] = {
        "model": model,
        "message": {"role": "assistant", "content": content},
        "done": done,
    }
    if done:
        payload["prompt_eval_count"] = 7
        payload["eval_count"] = 11
    return (json.dumps(payload) + "\n").encode()


def make_upstream(state: UpstreamState) -> FastAPI:
    app = FastAPI(title="fake-ollama")

    @app.get("/control/state")
    async def control_state() -> dict[str, Any]:
        return state.snapshot()

    @app.post("/control/release")
    async def control_release() -> dict[str, bool]:
        state.release()
        return {"released": True}

    @app.post("/api/generate")
    @app.post("/api/chat")
    async def chat(request: Request) -> Any:
        body = await request.json()
        model = str(body.get("model", ""))
        stream = bool(body.get("stream"))
        state.begin(model)

        if not stream:
            if model == "hold-unary" and state.requests == 1:
                while not state.released():
                    if await request.is_disconnected():
                        state.unary_disconnected.set()
                        break
                    await asyncio.sleep(0.01)
            return JSONResponse(
                {
                    "model": model,
                    "message": {"role": "assistant", "content": f"{model}:nonstream"},
                    "done": True,
                    "prompt_eval_count": 3,
                    "eval_count": 4,
                }
            )

        async def body_stream() -> AsyncIterator[bytes]:
            state.active_streams += 1
            try:
                if "slow-first" in model:
                    await asyncio.sleep(1.2)

                if "gated" in model:
                    yield _ollama_line(model, f"{model}:chunk-0")
                    while not state.released():
                        await asyncio.sleep(0.01)
                    yield _ollama_line(model, f"{model}:chunk-1")
                    yield _ollama_line(model, "", done=True)
                    return

                if "paced" in model:
                    # Large chunks make a paused client create real TCP
                    # backpressure instead of fitting entirely in socket buffers.
                    blob = "x" * (64 * 1024)
                    for index in range(24):
                        yield _ollama_line(model, f"{model}:{index}:{blob}")
                        await asyncio.sleep(0.01)
                    yield _ollama_line(model, "", done=True)
                    return

                for index in range(3):
                    yield _ollama_line(model, f"{model}:chunk-{index}")
                    await asyncio.sleep(0.01)
                yield _ollama_line(model, "", done=True)
            finally:
                state.active_streams -= 1
                state.closed_streams += 1

        return StreamingResponse(body_stream(), media_type="application/x-ndjson")

    return app


class UvicornServer:
    """Run a real uvicorn server in a background thread on an ephemeral port."""

    def __init__(self, app: FastAPI, *, lifespan: str = "on") -> None:
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=0,
            log_level="warning",
            access_log=False,
            lifespan=lifespan,
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.port = 0

    def start(self) -> None:
        self.thread.start()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if self.server.started:
                break
            if not self.thread.is_alive():
                raise RuntimeError("uvicorn thread exited before startup")
            time.sleep(0.01)
        else:
            self.server.should_exit = True
            self.thread.join(5)
            raise RuntimeError("uvicorn did not start within 10s")
        assert self.server.servers, "uvicorn started without a listener"
        self.port = self.server.servers[0].sockets[0].getsockname()[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(10)
        if self.thread.is_alive():
            raise RuntimeError("uvicorn did not stop within 10s")


@contextlib.contextmanager
def serve(app: FastAPI, *, lifespan: str = "on") -> Iterator[UvicornServer]:
    server = UvicornServer(app, lifespan=lifespan)
    server.start()
    try:
        yield server
    finally:
        server.stop()


class Gateway:
    def __init__(
        self,
        self_port: int,
        peer_port: int | None = None,
        *,
        self_model: str = "self-model",
        **routing: Any,
    ) -> None:
        peers = []
        if peer_port is not None:
            peers.append(
                PeerConfig(
                    name="node-b",
                    node_id="BBB",
                    address="127.0.0.1",
                    ollama_port=peer_port,
                    models=Models(default="peer-model", coding="peer-coding"),
                )
            )
        settings = Settings(
            gateway=GatewayConfig(bind_host="127.0.0.1", port=0),
            self=PeerConfig(
                name="node-a",
                node_id="AAA",
                address="127.0.0.1",
                ollama_port=self_port,
                models=Models(default=self_model),
            ),
            peers=peers,
            discovery=DiscoveryConfig(mode="static"),
            routing=RoutingConfig(**routing),
        )
        self.app = create_app(settings, gpu_monitor=_FakeGpu(), maintenance=False)


def chat_payload(*, stream: bool = False) -> dict[str, Any]:
    return {
        "model": "auto",
        "messages": [{"role": "user", "content": "write a python function with type hints"}],
        "stream": stream,
    }


async def wait_until(predicate, timeout: float = 5.0, interval: float = 0.02) -> Any:
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        last = await predicate()
        if last:
            return last
        await asyncio.sleep(interval)
    raise AssertionError(f"condition not reached within {timeout}s; last={last!r}")


async def admission_state(client: httpx.AsyncClient) -> dict[str, Any]:
    response = await client.get("/v1/metrics")
    assert response.status_code == 200, response.text
    return response.json()["admission"]


async def no_inflight(client: httpx.AsyncClient) -> dict[str, Any] | None:
    state = await admission_state(client)
    return state if state["inflight"] == 0 and state["waiters"] == 0 else None


async def one_waiter(client: httpx.AsyncClient) -> dict[str, Any] | None:
    state = await admission_state(client)
    return state if state["waiters"] == 1 else None


async def upstream_state(client: httpx.AsyncClient, base: str) -> dict[str, Any]:
    response = await client.get(f"{base}/control/state")
    assert response.status_code == 200, response.text
    return response.json()


async def release_upstream(client: httpx.AsyncClient, base: str) -> None:
    response = await client.post(f"{base}/control/release")
    assert response.status_code == 200, response.text


async def wait_active(admin: httpx.AsyncClient, base: str) -> dict[str, Any]:
    return await wait_until(
        lambda: _active(admin, base),
        timeout=4.0,
    )


async def _active(admin: httpx.AsyncClient, base: str) -> dict[str, Any] | None:
    state = await upstream_state(admin, base)
    return state if state["active_streams"] == 1 else None


async def _closed(admin: httpx.AsyncClient, base: str) -> dict[str, Any] | None:
    state = await upstream_state(admin, base)
    return state if state["closed_streams"] >= 1 and state["active_streams"] == 0 else None


async def cancel_request(task: asyncio.Task) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/chat/completions", chat_payload()),
        ("/v1/chat/completions", chat_payload(stream=True)),
        ("/v1/completions", {"prompt": "waiting"}),
    ],
)
async def test_disconnect_while_queued_never_reaches_backend(path, body) -> None:
    state = UpstreamState()
    with serve(make_upstream(state), lifespan="off") as upstream:
        gateway = Gateway(
            upstream.port,
            self_model="gated-model",
            max_inflight=1,
            max_waiters=1,
            queue_timeout_s=8,
        )
        with serve(gateway.app) as server:
            async with httpx.AsyncClient(base_url=server.url, trust_env=False) as client:
                async with client.stream(
                    "POST", "/v1/chat/completions", json=chat_payload(stream=True)
                ) as active:
                    await wait_active(client, upstream.url)
                    blocked = asyncio.create_task(client.post(path, json=body))
                    await wait_until(lambda: one_waiter(client))
                    await cancel_request(blocked)

                    async def drained():
                        metrics = await admission_state(client)
                        return metrics if metrics["waiters"] == 0 else None

                    metrics = await wait_until(drained, timeout=2)
                    assert metrics["inflight"] == 1
                    assert metrics["rejected_timeout"] == 0
                    replacement = asyncio.create_task(client.post(path, json=body))
                    await wait_until(lambda: one_waiter(client))
                    state.release()
                    assert b"[DONE]" in await active.aread()
                    assert (await replacement).status_code == 200
                await wait_until(lambda: no_inflight(client))
                assert (await upstream_state(client, upstream.url))["requests"] == 2


@pytest.mark.parametrize(
    ("path", "body"),
    [("/v1/chat/completions", chat_payload()), ("/v1/completions", {"prompt": "busy"})],
)
async def test_disconnect_during_unary_request_closes_upstream(path, body) -> None:
    state = UpstreamState()
    with serve(make_upstream(state), lifespan="off") as upstream:
        gateway = Gateway(upstream.port, self_model="hold-unary", max_inflight=1, max_waiters=0)
        with serve(gateway.app) as server:
            async with httpx.AsyncClient(base_url=server.url, trust_env=False) as client:
                try:
                    pending = asyncio.create_task(client.post(path, json=body))

                    async def started():
                        return (await upstream_state(client, upstream.url))["requests"] == 1

                    await wait_until(started)
                    await cancel_request(pending)
                    await wait_until(lambda: no_inflight(client), timeout=2)
                    assert await asyncio.to_thread(state.unary_disconnected.wait, 2)
                    assert (await client.post(path, json=body)).status_code == 200
                finally:
                    state.release()


async def test_disconnect_before_first_chunk_releases_slot() -> None:
    upstream_state_obj = UpstreamState()
    with serve(make_upstream(upstream_state_obj), lifespan="off") as upstream:
        gateway = Gateway(
            upstream.port, self_model="slow-first-model", max_inflight=1, max_waiters=0
        )
        with serve(gateway.app) as gateway_server:
            async with (
                httpx.AsyncClient(
                    trust_env=False, base_url=gateway_server.url, timeout=15.0
                ) as client,
                httpx.AsyncClient(trust_env=False, timeout=5.0) as admin,
            ):
                request = client.stream(
                    "POST", "/v1/chat/completions", json=chat_payload(stream=True)
                )
                response = await request.__aenter__()
                try:
                    assert response.status_code == 200
                    await wait_active(admin, upstream.url)
                    assert (await admission_state(client))["inflight"] == 1
                finally:
                    await request.__aexit__(None, None, None)

                await wait_until(lambda: no_inflight(client))
                await wait_until(lambda: _closed(admin, upstream.url), timeout=5.0)
                after = await client.post("/v1/chat/completions", json=chat_payload())
                assert after.status_code == 200
                assert "slow-first-model:nonstream" in after.text


async def test_disconnect_after_first_chunk_releases_slot() -> None:
    upstream_state_obj = UpstreamState()
    with serve(make_upstream(upstream_state_obj), lifespan="off") as upstream:
        gateway = Gateway(upstream.port, self_model="gated-model", max_inflight=1, max_waiters=0)
        with serve(gateway.app) as gateway_server:
            async with (
                httpx.AsyncClient(
                    trust_env=False, base_url=gateway_server.url, timeout=15.0
                ) as client,
                httpx.AsyncClient(trust_env=False, timeout=5.0) as admin,
            ):
                async with client.stream(
                    "POST", "/v1/chat/completions", json=chat_payload(stream=True)
                ) as response:
                    assert response.status_code == 200
                    lines = response.aiter_lines()
                    first = await anext(lines)
                    assert "gated-model:chunk-0" in first
                    await wait_active(admin, upstream.url)
                    assert (await admission_state(client))["inflight"] == 1

                await wait_until(lambda: no_inflight(client))
                await wait_until(lambda: _closed(admin, upstream.url), timeout=5.0)
                await release_upstream(admin, upstream.url)
                after = await client.post("/v1/chat/completions", json=chat_payload())
                assert after.status_code == 200
                assert "gated-model:nonstream" in after.text


async def test_saturated_gateway_rejects_immediately_and_recovers() -> None:
    upstream_state_obj = UpstreamState()
    with serve(make_upstream(upstream_state_obj), lifespan="off") as upstream:
        gateway = Gateway(upstream.port, self_model="gated-model", max_inflight=1, max_waiters=0)
        with serve(gateway.app) as gateway_server:
            async with (
                httpx.AsyncClient(
                    trust_env=False, base_url=gateway_server.url, timeout=15.0
                ) as client,
                httpx.AsyncClient(trust_env=False, timeout=5.0) as admin,
            ):
                async with client.stream(
                    "POST", "/v1/chat/completions", json=chat_payload(stream=True)
                ) as response:
                    assert response.status_code == 200
                    lines = response.aiter_lines()
                    first = await anext(lines)
                    assert "gated-model:chunk-0" in first
                    await wait_active(admin, upstream.url)
                    before = await upstream_state(admin, upstream.url)

                    async with httpx.AsyncClient(
                        trust_env=False, base_url=gateway_server.url, timeout=5.0
                    ) as second:
                        busy = await second.post("/v1/chat/completions", json=chat_payload())
                    assert busy.status_code == 503
                    assert busy.json()["error"]["code"] == "server_busy"
                    after = await upstream_state(admin, upstream.url)
                    assert after["requests"] == before["requests"]

                    await release_upstream(admin, upstream.url)
                    rest = [line async for line in lines]
                    assert any("[DONE]" in line for line in rest)
                    state = await admission_state(client)
                    assert state["rejected_busy"] == 1

                await wait_until(lambda: no_inflight(client))
                retry = await client.post("/v1/chat/completions", json=chat_payload())
                assert retry.status_code == 200


async def test_queue_timeout_returns_503_and_recovers() -> None:
    upstream_state_obj = UpstreamState()
    with serve(make_upstream(upstream_state_obj), lifespan="off") as upstream:
        gateway = Gateway(
            upstream.port,
            self_model="gated-model",
            max_inflight=1,
            max_waiters=1,
            queue_timeout_s=0.25,
        )
        with serve(gateway.app) as gateway_server:
            async with (
                httpx.AsyncClient(
                    trust_env=False, base_url=gateway_server.url, timeout=15.0
                ) as client,
                httpx.AsyncClient(trust_env=False, timeout=5.0) as admin,
            ):
                async with client.stream(
                    "POST", "/v1/chat/completions", json=chat_payload(stream=True)
                ) as response:
                    assert response.status_code == 200
                    lines = response.aiter_lines()
                    first = await anext(lines)
                    assert "gated-model:chunk-0" in first
                    await wait_active(admin, upstream.url)

                    started = time.monotonic()
                    async with httpx.AsyncClient(
                        trust_env=False, base_url=gateway_server.url, timeout=5.0
                    ) as second:
                        timed_out = await second.post("/v1/chat/completions", json=chat_payload())
                    elapsed = time.monotonic() - started
                    assert timed_out.status_code == 503
                    assert timed_out.json()["error"]["code"] == "queue_timeout"
                    assert elapsed >= 0.2

                    state = await admission_state(client)
                    assert state["inflight"] == 1
                    assert state["waiters"] == 0
                    assert state["rejected_timeout"] == 1

                    await release_upstream(admin, upstream.url)
                    rest = [line async for line in lines]
                    assert any("[DONE]" in line for line in rest)

                await wait_until(lambda: no_inflight(client))
                retry = await client.post("/v1/chat/completions", json=chat_payload())
                assert retry.status_code == 200


async def test_slow_client_holds_slot_then_releases() -> None:
    upstream_state_obj = UpstreamState()
    with serve(make_upstream(upstream_state_obj), lifespan="off") as upstream:
        gateway = Gateway(
            upstream.port,
            self_model="paced-model",
            max_inflight=1,
            max_waiters=1,
            queue_timeout_s=5.0,
        )
        with serve(gateway.app) as gateway_server:
            # A Linux loopback socket can buffer the entire response. Bound
            # both sending sockets before accept so the pause really propagates.
            for service in (upstream, gateway_server):
                listener = service.server.servers[0].sockets[0]
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 64 * 1024)
            transport = httpx.AsyncHTTPTransport(
                socket_options=[(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)]
            )
            async with (
                httpx.AsyncClient(
                    trust_env=False, base_url=gateway_server.url, timeout=20.0, transport=transport
                ) as client,
                httpx.AsyncClient(trust_env=False, timeout=5.0) as _admin,
            ):
                async with client.stream(
                    "POST", "/v1/chat/completions", json=chat_payload(stream=True)
                ) as response:
                    assert response.status_code == 200
                    lines = response.aiter_lines()
                    first = await anext(lines)
                    assert "paced-model:0:" in first

                    # A slow reader pauses while the upstream still has ~1.5 MiB
                    # to deliver. The gateway must keep the only slot until the
                    # stream finishes, and the second request must wait rather
                    # than be rejected as saturated.
                    await asyncio.sleep(0.5)
                    assert (await admission_state(client))["inflight"] == 1
                    upstream_mid = await upstream_state(_admin, upstream.url)
                    assert upstream_mid["active_streams"] == 1
                    async with httpx.AsyncClient(
                        trust_env=False, base_url=gateway_server.url, timeout=20.0
                    ) as second:
                        queued = asyncio.create_task(
                            second.post("/v1/chat/completions", json=chat_payload())
                        )
                        await wait_until(lambda: one_waiter(client))
                        assert not queued.done()
                        rest = [line async for line in lines]
                        assert any("[DONE]" in line for line in rest)
                        second_response = await queued
                    assert second_response.status_code == 200
                    assert "paced-model:nonstream" in second_response.text

                await wait_until(lambda: no_inflight(client))
                state = await admission_state(client)
                assert state["rejected_busy"] == 0
                assert state["rejected_timeout"] == 0


async def test_stopped_self_node_fails_over_to_peer() -> None:
    state_a = UpstreamState()
    state_b = UpstreamState()
    with (
        serve(make_upstream(state_a), lifespan="off") as upstream_a,
        serve(make_upstream(state_b), lifespan="off") as upstream_b,
    ):
        gateway = Gateway(upstream_a.port, peer_port=upstream_b.port)
        with serve(gateway.app) as gateway_server:
            async with httpx.AsyncClient(
                trust_env=False, base_url=gateway_server.url, timeout=15.0
            ) as client:
                before_stop = await client.post("/v1/chat/completions", json=chat_payload())
                assert before_stop.status_code == 200
                assert "self-model:nonstream" in before_stop.text

                upstream_a.stop()
                with pytest.raises(httpx.HTTPError):
                    async with httpx.AsyncClient(trust_env=False, timeout=2.0) as probe:
                        await probe.get(f"{upstream_a.url}/health")

                chat = await client.post("/v1/chat/completions", json=chat_payload())
                assert chat.status_code == 200
                assert "peer-coding:nonstream" in chat.text

                async with client.stream(
                    "POST", "/v1/chat/completions", json=chat_payload(stream=True)
                ) as response:
                    assert response.status_code == 200
                    body = "".join([line async for line in response.aiter_lines()])
                assert "peer-coding:chunk-0" in body
                assert "data: [DONE]" in body

                async with httpx.AsyncClient(trust_env=False, timeout=5.0) as admin:
                    peer_state = await upstream_state(admin, upstream_b.url)
                assert peer_state["requests"] >= 2
                assert "peer-coding" in peer_state["models"]
