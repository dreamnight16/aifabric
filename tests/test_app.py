"""app 模块(create_app)测试: 端点、鉴权、绑定安全、chat 接线。"""

import pytest
from fastapi.testclient import TestClient

from aifabric.app import _RateLimiter, _sse_stream, create_app
from aifabric.config import GatewayConfig, Models, PeerConfig, Settings


def make_settings(bind="127.0.0.1", api_key=""):
    selfcfg = PeerConfig(
        name="node-a",
        node_id="AAA",
        address="127.0.0.1",
        cluster_key="cluster-secret",
        models=Models(default="qwen3.5:9b", reasoning="deepseek-r1:14b"),
    )
    peer = PeerConfig(
        name="node-b",
        node_id="BBB",
        address="100.1.2.3",
        models=Models(simple="qwen3.5:4b", default="qwen3.5:9b"),
    )
    return Settings(
        gateway=GatewayConfig(bind_host=bind, api_key=api_key, port=4000),
        self=selfcfg,
        peers=[peer],
    )


def test_health():
    c = TestClient(create_app(make_settings()))
    assert c.get("/health").status_code == 200


def test_models_lists_self_peer_and_aliases():
    c = TestClient(create_app(make_settings()))
    ids = [m["id"] for m in c.get("/v1/models").json()["data"]]
    assert "qwen3.5:9b" in ids
    assert "deepseek-r1:14b" in ids
    assert "qwen3.5:4b" in ids
    assert "auto" in ids
    assert "self/reasoning" in ids


def test_peers_requires_cluster_key():
    c = TestClient(create_app(make_settings()))
    assert c.get("/v1/peers").status_code == 401
    assert c.get("/v1/peers", headers={"x-cluster-key": "cluster-secret"}).status_code == 200


def test_no_cluster_key_configured_refuses_peers():
    s = make_settings()
    s.self.cluster_key = ""
    c = TestClient(create_app(s))
    assert c.get("/v1/peers").status_code == 401  # gossip disabled -> refuse


def test_announce_merges_and_gates():
    c = TestClient(create_app(make_settings()))
    # wrong cluster key -> 401
    assert (
        c.post(
            "/v1/announce",
            headers={"x-cluster-key": "bad"},
            json={"name": "x", "address": "1.2.3.4"},
        ).status_code
        == 401
    )
    # correct -> 200 and peer appears
    good = {
        "node_id": "CCC",
        "name": "newnode",
        "address": "100.9.9.9",
        "models": {"simple": "m:1b"},
    }
    assert (
        c.post("/v1/announce", headers={"x-cluster-key": "cluster-secret"}, json=good).status_code
        == 200
    )
    peers = c.get("/v1/peers", headers={"x-cluster-key": "cluster-secret"}).json()["peers"]
    assert any(p["node_id"] == "CCC" for p in peers)


def test_chat_requires_messages():
    c = TestClient(create_app(make_settings()))
    assert c.post("/v1/chat/completions", json={"messages": []}).status_code == 400


def test_chat_routes_via_plan(monkeypatch):
    c = TestClient(create_app(make_settings()))
    canned = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": "qwen3.5:9b",
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}
        ],
    }

    async def fake_run_chat(targets, req, messages, registry):
        return canned, targets[0]

    monkeypatch.setattr("aifabric.app.run_chat", fake_run_chat)
    r = c.post(
        "/v1/chat/completions", json={"messages": [{"role": "user", "content": "写个 quicksort"}]}
    )
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == "hi"


def test_chat_stream_error_surface(monkeypatch):
    c = TestClient(create_app(make_settings()))

    async def fake_run_stream(targets, req, messages, registry):
        raise __import__("aifabric.errors", fromlist=["NoBackendAvailable"]).NoBackendAvailable(
            "no backends"
        )
        yield None  # pragma: no cover

    monkeypatch.setattr("aifabric.app.run_stream", fake_run_stream)
    r = c.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "hi"}], "stream": True},
    )
    assert r.status_code == 200
    assert '"error"' in r.text
    assert "no_backend_available" in r.text
    assert "[DONE]" not in r.text


def test_nonloopback_bind_requires_api_key():
    s = make_settings(bind="0.0.0.0", api_key="")
    with pytest.raises(RuntimeError), TestClient(create_app(s)):
        pass


def test_nonloopback_bind_ok_with_api_key():
    s = make_settings(bind="0.0.0.0", api_key="s3cret")
    c = TestClient(create_app(s))
    # no bearer -> 401
    assert c.get("/v1/models").status_code == 401
    assert c.get("/v1/models", headers={"authorization": "Bearer s3cret"}).status_code == 200


# ---- security behaviors added in the open-source hardening pass ----


def test_health_leaks_no_topology():
    """/health is liveness only — it must never expose the node_id unauthenticated."""
    body = TestClient(create_app(make_settings())).get("/health").json()
    assert body["status"] == "ok"
    assert "node_id" not in body


def test_status_requires_cluster_key():
    c = TestClient(create_app(make_settings()))
    assert c.get("/status").status_code == 401
    assert c.get("/status", headers={"x-cluster-key": "cluster-secret"}).status_code == 200


def test_status_gated_by_cluster_not_just_api_key():
    """/status returns the whole peer snapshot (topology), so a mere client api_key
    must NOT unlock it — only the cluster_key (what peers hold) may."""
    s = make_settings()
    s.gateway.api_key = "client-key"
    c = TestClient(create_app(s))
    assert c.get("/status", headers={"authorization": "Bearer client-key"}).status_code == 401
    assert c.get("/status", headers={"x-cluster-key": "cluster-secret"}).status_code == 200


def test_auth_wrong_bearer_401():
    """Timing-safe compare: an incorrect bearer must fail, not fall through."""
    s = make_settings()
    s.gateway.api_key = "s3cret"
    c = TestClient(create_app(s))
    assert c.get("/v1/models", headers={"authorization": "Bearer wrong"}).status_code == 401
    assert c.get("/v1/models", headers={"authorization": "Bearer s3cret"}).status_code == 200


def test_metrics_requires_api_key():
    s = make_settings()
    s.gateway.api_key = "s3cret"
    c = TestClient(create_app(s))
    assert c.get("/v1/metrics").status_code == 401
    assert c.get("/v1/metrics", headers={"authorization": "Bearer s3cret"}).status_code == 200


def test_models_peer_labels_deidentified():
    """A peer's models must be labelled "peer", never its hostname — no topology leak."""
    c = TestClient(create_app(make_settings()))
    owned = {m["id"]: m["owned_by"] for m in c.get("/v1/models").json()["data"]}
    assert owned.get("deepseek-r1:14b") == "self"
    assert owned.get("qwen3.5:4b") == "peer"
    assert owned.get("qwen3.5:9b") == "self"  # self is inserted before peers
    assert "node-a" not in "".join(owned.values())
    assert "node-b" not in "".join(owned.values())


def test_body_limit_rejects_oversized():
    """An oversized Content-Length is rejected up front with 413, before JSON parsing."""
    c = TestClient(create_app(make_settings()))
    big = b"x" * (9 * 1024 * 1024)  # > 8 MiB cap
    r = c.post("/v1/chat/completions", content=big, headers={"content-type": "application/json"})
    assert r.status_code == 413


def test_body_limit_rejects_chunked_without_content_length():
    """A chunked body that omits Content-Length must still hit the 8 MiB cap."""
    c = TestClient(create_app(make_settings()))

    def chunks():
        for _ in range(9):
            yield b"x" * (1024 * 1024)

    r = c.post(
        "/v1/chat/completions", content=chunks(), headers={"content-type": "application/json"}
    )
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "request_too_large"


async def test_sse_stream_stops_and_closes_upstream_on_disconnect(monkeypatch):
    """Once the client is gone, stop yielding and close the upstream generator."""
    state = {"closed": False, "chunks": 0}

    async def fake_run_stream(targets, req, messages, registry):
        try:
            for i in range(3):
                state["chunks"] += 1
                yield {"choices": [{"delta": {"content": str(i)}}]}, None
        finally:
            state["closed"] = True

    class FakeRequest:
        def __init__(self):
            self.calls = 0

        async def is_disconnected(self):
            self.calls += 1
            return self.calls > 1

    monkeypatch.setattr("aifabric.app.run_stream", fake_run_stream)
    out = [item async for item in _sse_stream(FakeRequest(), [], object(), [], None, {"errors": 0})]

    assert len(out) == 1
    assert "data: " in out[0]
    assert "[DONE]" not in "".join(out)
    assert state["closed"] is True


# ------------------------------------------------------------- rate limiting
def test_rate_limiter_blocks_overflow():
    rl = _RateLimiter(per_minute=2)
    k = "1.2.3.4"
    assert rl.allow(k) is True
    assert rl.allow(k) is True
    assert rl.allow(k) is False  # 3rd within the window is throttled


def test_rate_limiter_zero_disabled():
    rl = _RateLimiter(per_minute=0)
    assert all(rl.allow("x") for _ in range(50))  # never throttled


def test_rate_limit_returns_429_after_cap(monkeypatch):
    s = make_settings()
    s.routing.rate_per_minute = 1

    async def fake_run_chat(targets, req, messages, registry):
        return {
            "id": "x",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
        }, targets[0]

    monkeypatch.setattr("aifabric.app.run_chat", fake_run_chat)
    c = TestClient(create_app(s))
    assert (
        c.post(
            "/v1/chat/completions", json={"messages": [{"role": "user", "content": "a"}]}
        ).status_code
        == 200
    )
    assert (
        c.post(
            "/v1/chat/completions", json={"messages": [{"role": "user", "content": "b"}]}
        ).status_code
        == 429
    )


# ------------------------------------------------- routing / request errors
def test_chat_invalid_body_returns_400():
    c = TestClient(create_app(make_settings()))
    assert c.post("/v1/chat/completions", json={"messages": "not-a-list"}).status_code == 400


def test_chat_no_backend_returns_503(monkeypatch):
    from aifabric.errors import NoBackendAvailable

    async def fake_run_chat(targets, req, messages, registry):
        raise NoBackendAvailable("nothing")

    monkeypatch.setattr("aifabric.app.run_chat", fake_run_chat)
    c = TestClient(create_app(make_settings()))
    assert (
        c.post(
            "/v1/chat/completions", json={"messages": [{"role": "user", "content": "hi"}]}
        ).status_code
        == 503
    )


def test_completions_no_local_model_returns_503():
    s = make_settings()
    s.self.models = Models()  # no default/general empty -> nothing to route
    c = TestClient(create_app(s))
    assert c.post("/v1/completions", json={"prompt": "hi"}).status_code == 503


def test_announce_bad_address_returns_400():
    """An announce carrying a link-local/metadata address must be rejected (SSRF)."""
    c = TestClient(create_app(make_settings()))
    r = c.post(
        "/v1/announce",
        headers={"x-cluster-key": "cluster-secret"},
        json={"name": "evil", "address": "169.254.169.254"},
    )
    assert r.status_code == 400


# --------------------------------------------------------- system prompt
def test_system_prompt_prepended(monkeypatch):
    s = make_settings()
    s.gateway.extra_system_prompt = "BE SYSTEMATIC"
    captured = {}

    async def fake_run_chat(targets, req, messages, registry):
        captured["messages"] = messages
        return {
            "id": "x",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
        }, targets[0]

    monkeypatch.setattr("aifabric.app.run_chat", fake_run_chat)
    c = TestClient(create_app(s))
    r = c.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "do it"}]})
    assert r.status_code == 200
    assert captured["messages"][0].role == "system"
    assert captured["messages"][0].content == "BE SYSTEMATIC"


def test_system_prompt_concats_existing_system(monkeypatch):
    s = make_settings()
    s.gateway.extra_system_prompt = "EXTRA"
    captured = {}

    async def fake_run_chat(targets, req, messages, registry):
        captured["messages"] = messages
        return {
            "id": "x",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
        }, targets[0]

    monkeypatch.setattr("aifabric.app.run_chat", fake_run_chat)
    c = TestClient(create_app(s))
    c.post(
        "/v1/chat/completions",
        json={
            "messages": [
                {"role": "system", "content": "ORIGINAL"},
                {"role": "user", "content": "hi"},
            ]
        },
    )
    assert captured["messages"][0].content == "ORIGINAL\n\nEXTRA"
