"""End-to-end admission behavior through the FastAPI app (in-process ASGI)."""

import asyncio
import json

import httpx
import pytest

from aifabric.app import create_app
from aifabric.config import GatewayConfig, Models, PeerConfig, RoutingConfig, Settings
from aifabric.peers import PeerRegistry


class FakeGpu:
    async def snapshot(self):
        return None

    async def is_busy(self):
        return False


def make_settings(**routing):
    return Settings(
        gateway=GatewayConfig(bind_host="127.0.0.1", port=4000),
        self=PeerConfig(
            name="node-a",
            node_id="AAA",
            address="127.0.0.1",
            cluster_key="cluster-secret",
            models=Models(default="qwen3.5:9b"),
        ),
        routing=RoutingConfig(**routing),
    )


def make_app(**routing):
    return create_app(make_settings(**routing), gpu_monitor=FakeGpu(), maintenance=False)


def payload(stream=False):
    return {
        "model": "auto",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": stream,
    }


async def wait_for_metrics(client, predicate, timeout=2.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        state = (await client.get("/v1/metrics")).json()["admission"]
        if predicate(state):
            return state
        await asyncio.sleep(0.01)
    raise AssertionError(f"metrics condition not reached: {state}")


async def asgi_call(app, incoming, *, stream):
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "method": "POST",
        "path": "/v1/chat/completions",
        "headers": [(b"content-type", b"application/json")],
        "query_string": b"",
    }
    body = json.dumps(payload(stream)).encode()

    async def receive():
        nonlocal body
        if body:
            chunk, body = body, None
            return {"type": "http.request", "body": chunk}
        await incoming.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        pass

    await app(scope, receive, send)


async def test_already_disconnected_client_does_not_start_work(monkeypatch):
    app = make_app(max_inflight=1)
    gone = asyncio.Event()
    gone.set()
    started = asyncio.Event()

    async def fake_run_chat(targets, *args):
        started.set()
        return {}, targets[0]

    monkeypatch.setattr("aifabric.app.run_chat", fake_run_chat)
    await asgi_call(app, gone, stream=False)
    assert not started.is_set()


async def test_asgi_24_disconnect_without_first_byte_cancels_stream(monkeypatch):
    app = make_app(max_inflight=1)
    gone, started, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def fake_run_stream(targets, *args):
        started.set()
        try:
            await asyncio.Event().wait()
            yield {}, targets[0]
        finally:
            closed.set()

    monkeypatch.setattr("aifabric.app.run_stream", fake_run_stream)
    pending = asyncio.create_task(asgi_call(app, gone, stream=True))
    await asyncio.wait_for(started.wait(), 1)
    gone.set()
    await asyncio.wait_for(pending, 1)
    assert closed.is_set()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/v1/metrics")).json()["admission"]["inflight"] == 0


@pytest.mark.parametrize("model", ["auto", "mini"])
async def test_queued_chat_rechecks_peer_health_before_spending_only_attempt(monkeypatch, model):
    settings = make_settings(max_inflight=1, max_waiters=1, max_attempts=1)
    settings.peers.append(PeerConfig(name="fast", node_id="BBB", models=Models(simple="mini")))
    registry = PeerRegistry(settings)
    app = create_app(settings, registry=registry, gpu_monitor=FakeGpu(), maintenance=False)
    hold = asyncio.Event()
    selected = []

    async def fake_run_chat(targets, *args):
        assert len(targets) == 1
        selected.append(targets[0].node_key)
        await hold.wait()
        return {"choices": []}, targets[0]

    monkeypatch.setattr("aifabric.app.run_chat", fake_run_chat)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

        async def post():
            body = {**payload(), "task": "simple", "model": model}
            return await client.post("/v1/chat/completions", json=body)

        first = asyncio.create_task(post())
        await wait_for_metrics(client, lambda m: m["inflight"] == 1)
        second = asyncio.create_task(post())
        await wait_for_metrics(client, lambda m: m["waiters"] == 1)
        registry.mark_failed("BBB")
        hold.set()
        results = await asyncio.gather(first, second)
        assert [r.status_code for r in results] == [200, 200]
        assert selected == ["BBB", "self"]


async def test_reject_when_inflight_and_waiters_are_full(monkeypatch):
    app = make_app(max_inflight=1, max_waiters=1, queue_timeout_s=1.0)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def fake_run_chat(targets, req, messages, registry):
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
        return {"id": "chatcmpl-1", "choices": []}, targets[0]

    monkeypatch.setattr("aifabric.app.run_chat", fake_run_chat)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        first = asyncio.create_task(client.post("/v1/chat/completions", json=payload()))
        await asyncio.wait_for(started.wait(), 1.0)
        second = asyncio.create_task(client.post("/v1/chat/completions", json=payload()))
        await wait_for_metrics(client, lambda s: s["waiters"] == 1)

        busy = await client.post("/v1/chat/completions", json=payload())
        assert busy.status_code == 503
        assert busy.json()["error"]["code"] == "server_busy"

        release.set()
        responses = await asyncio.gather(first, second)
        assert [r.status_code for r in responses] == [200, 200]
        state = (await client.get("/v1/metrics")).json()["admission"]
        assert state["enabled"] is True
        assert state["inflight"] == 0
        assert state["waiters"] == 0
        assert state["rejected_busy"] == 1


async def test_queue_timeout_returns_503_and_recovers(monkeypatch):
    app = make_app(max_inflight=1, max_waiters=1, queue_timeout_s=0.05)
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_run_chat(targets, req, messages, registry):
        started.set()
        await release.wait()
        return {"id": "chatcmpl-1", "choices": []}, targets[0]

    monkeypatch.setattr("aifabric.app.run_chat", fake_run_chat)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        first = asyncio.create_task(client.post("/v1/chat/completions", json=payload()))
        await asyncio.wait_for(started.wait(), 1.0)
        timed_out = await client.post("/v1/chat/completions", json=payload())
        assert timed_out.status_code == 503
        assert timed_out.json()["error"]["code"] == "queue_timeout"

        release.set()
        assert (await first).status_code == 200
        state = (await client.get("/v1/metrics")).json()["admission"]
        assert state["inflight"] == 0
        assert state["waiters"] == 0
        assert state["rejected_timeout"] == 1


async def test_stream_cancellation_releases_slot(monkeypatch):
    app = make_app(max_inflight=1, max_waiters=1, queue_timeout_s=1.0)
    started = asyncio.Event()
    closed = asyncio.Event()

    async def fake_run_stream(targets, req, messages, registry):
        started.set()
        try:
            while True:
                await asyncio.sleep(0.01)
                chunk = {"id": "chunk", "choices": [{"index": 0, "delta": {"content": "x"}}]}
                yield chunk, targets[0]
        finally:
            closed.set()

    async def fake_run_chat(targets, req, messages, registry):
        return {"id": "chatcmpl-1", "choices": []}, targets[0]

    monkeypatch.setattr("aifabric.app.run_stream", fake_run_stream)
    monkeypatch.setattr("aifabric.app.run_chat", fake_run_chat)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        streaming = asyncio.create_task(
            client.post("/v1/chat/completions", json=payload(stream=True))
        )
        await asyncio.wait_for(started.wait(), 1.0)
        streaming.cancel()
        with pytest.raises(asyncio.CancelledError):
            await streaming
        await asyncio.sleep(0.05)
        assert closed.is_set()

        state = (await client.get("/v1/metrics")).json()["admission"]
        assert state["inflight"] == 0
        assert state["waiters"] == 0

        after = await client.post("/v1/chat/completions", json=payload())
        assert after.status_code == 200


async def test_stream_completion_releases_slot(monkeypatch):
    app = make_app(max_inflight=1, max_waiters=0)

    async def fake_run_stream(targets, req, messages, registry):
        yield {"id": "chunk", "choices": [{"index": 0, "delta": {"content": "ok"}}]}, targets[0]

    async def fake_run_chat(targets, req, messages, registry):
        return {"id": "chatcmpl-1", "choices": []}, targets[0]

    monkeypatch.setattr("aifabric.app.run_stream", fake_run_stream)
    monkeypatch.setattr("aifabric.app.run_chat", fake_run_chat)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/v1/chat/completions", json=payload(stream=True))
        assert response.status_code == 200
        assert "data: [DONE]" in response.text
        state = (await client.get("/v1/metrics")).json()["admission"]
        assert state["inflight"] == 0
        assert state["waiters"] == 0


async def test_completions_release_slot_after_backend_failure(monkeypatch):
    app = make_app(max_inflight=1, max_waiters=0)
    real_client = httpx.AsyncClient

    class FailingClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, *args, **kwargs):
            raise httpx.ConnectError("upstream down")

    monkeypatch.setattr("aifabric.app.httpx.AsyncClient", FailingClient)

    transport = httpx.ASGITransport(app=app)
    async with real_client(transport=transport, base_url="http://test") as client:
        response = await client.post("/v1/completions", json={"model": "auto", "prompt": "hello"})
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "backend_error"
        state = (await client.get("/v1/metrics")).json()["admission"]
        assert state["inflight"] == 0
        assert state["waiters"] == 0


async def test_default_admission_is_disabled_and_reported(monkeypatch):
    app = make_app()

    async def fake_run_chat(targets, req, messages, registry):
        return {"id": "chatcmpl-1", "choices": []}, targets[0]

    monkeypatch.setattr("aifabric.app.run_chat", fake_run_chat)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/v1/chat/completions", json=payload())
        assert response.status_code == 200
        state = (await client.get("/v1/metrics")).json()["admission"]
        assert state["enabled"] is False
        assert state["max_inflight"] == 0
        assert state["inflight"] == 0


async def test_stream_holds_slot_until_generator_finishes(monkeypatch):
    app = make_app(max_inflight=1, max_waiters=1, queue_timeout_s=1.0)
    stream_started = asyncio.Event()
    finish_stream = asyncio.Event()
    chat_started = asyncio.Event()

    async def fake_run_stream(targets, req, messages, registry):
        stream_started.set()
        yield {"id": "chunk", "choices": [{"index": 0, "delta": {"content": "x"}}]}, targets[0]
        await finish_stream.wait()
        yield (
            {"id": "chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            targets[0],
        )

    async def fake_run_chat(targets, req, messages, registry):
        chat_started.set()
        return {"id": "chatcmpl-1", "choices": []}, targets[0]

    monkeypatch.setattr("aifabric.app.run_stream", fake_run_stream)
    monkeypatch.setattr("aifabric.app.run_chat", fake_run_chat)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        streaming = asyncio.create_task(
            client.post("/v1/chat/completions", json=payload(stream=True))
        )
        await asyncio.wait_for(stream_started.wait(), 1.0)
        state = await wait_for_metrics(client, lambda s: s["inflight"] == 1)
        assert state["waiters"] == 0

        queued = asyncio.create_task(client.post("/v1/chat/completions", json=payload()))
        state = await wait_for_metrics(client, lambda s: s["waiters"] == 1)
        assert state["inflight"] == 1
        assert not chat_started.is_set()

        finish_stream.set()
        responses = await asyncio.gather(streaming, queued)
        assert [r.status_code for r in responses] == [200, 200]
        assert chat_started.is_set()
        state = (await client.get("/v1/metrics")).json()["admission"]
        assert state["inflight"] == 0
        assert state["waiters"] == 0
