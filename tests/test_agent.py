"""agent 模块测试: gpu_info 解析与自动降级、/health、/metrics 及 cluster_key 鉴权。"""

import subprocess

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from aifabric.agent import _check_cluster, create_agent_app, gpu_info
from aifabric.config import GatewayConfig, Models, PeerConfig, Settings


def make_settings(cluster_key="agent-secret"):
    return Settings(
        self=PeerConfig(
            name="node-a",
            node_id="AAA",
            address="127.0.0.1",
            cluster_key=cluster_key,
            models=Models(default="qwen3.5:9b"),
        )
    )


# ---------------------------------------------------------------- gpu_info
def _comp(rc=0, out="NVIDIA virtual GPU, 63, 10923, 12227"):
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=out, stderr="")


def test_gpu_info_parses(monkeypatch):
    monkeypatch.setattr("subprocess.run", lambda *a, **k: _comp())
    info = gpu_info()
    assert info["name"] == "NVIDIA virtual GPU"
    assert info["util"] == 63.0
    assert info["vram_used"] == 10923.0
    assert info["vram_total"] == 12227.0


def test_gpu_info_nonzero_rc_returns_none(monkeypatch):
    monkeypatch.setattr("subprocess.run", lambda *a, **k: _comp(rc=1))
    assert gpu_info() is None


def test_gpu_info_bad_gpu_subprocess_returns_none(monkeypatch):
    monkeypatch.setattr("subprocess.run", lambda *a, **k: _comp(out=""))
    assert gpu_info() is None


def test_gpu_info_exception_returns_none(monkeypatch):
    def boom(*a, **k):
        raise OSError("nvidia-smi not found")

    monkeypatch.setattr("subprocess.run", boom)
    assert gpu_info() is None


# ------------------------------------------------------------- agent app
def test_health_ok():
    c = TestClient(create_agent_app(make_settings()))
    assert c.get("/health").status_code == 200
    assert c.get("/health").json() == {"status": "ok"}


def test_metrics_requires_cluster_key():
    c = TestClient(create_agent_app(make_settings()))
    assert c.get("/metrics").status_code == 401
    assert c.get("/metrics", headers={"x-cluster-key": "agent-secret"}).status_code == 200


def test_metrics_no_cluster_key_configured_open(monkeypatch):
    s = make_settings(cluster_key="")
    monkeypatch.setattr("aifabric.agent.gpu_info", lambda: {"name": "x", "util": 1})
    c = TestClient(create_agent_app(s))
    r = c.get("/metrics")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["gpu"]["name"] == "x"


def test_metrics_wraps_gpu_none():
    """When nvidia-smi isn't present the agent must report ok=False, not crash."""
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr("aifabric.agent.gpu_info", lambda: None)
    try:
        c = TestClient(create_agent_app(make_settings()))
        r = c.get("/metrics", headers={"x-cluster-key": "agent-secret"})
        assert r.status_code == 200
        assert r.json()["ok"] is False
        assert r.json()["gpu"] is None
    finally:
        monkeypatch.undo()


# ---- security behaviors added in the open-source hardening pass ----


def test_agent_nonloopback_bind_refuses_without_cluster_key():
    """An agent reachable off-loopback with no cluster_key must refuse to start."""
    s = Settings(
        gateway=GatewayConfig(bind_host="0.0.0.0"),
        self=PeerConfig(name="node-a", node_id="AAA", address="127.0.0.1", cluster_key=""),
    )
    with pytest.raises(RuntimeError), TestClient(create_agent_app(s)):
        pass


def _scope(headers=()):
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/metrics",
        "headers": headers,
        "query_string": b"",
        "client": ("1.2.3.4", 1000),
        "server": ("x", 80),
    }


def test_check_cluster_nonloopback_no_key_raises():
    """Fail-closed: a non-loopback agent with no cluster_key rejects every probe."""
    s = Settings(
        gateway=GatewayConfig(bind_host="0.0.0.0"),
        self=PeerConfig(name="node-a", node_id="AAA", address="127.0.0.1", cluster_key=""),
    )
    with pytest.raises(
        __import__("aifabric.errors", fromlist=["AuthenticationRequired"]).AuthenticationRequired
    ):
        _check_cluster(s, Request(_scope()))


def test_check_cluster_wrong_key_rejected():
    """Timing-safe compare: a mismatched x-cluster-key must be rejected."""
    s = make_settings(cluster_key="real-secret")
    req = Request(_scope(headers=[(b"x-cluster-key", b"wrong")]))
    with pytest.raises(
        __import__("aifabric.errors", fromlist=["AuthenticationRequired"]).AuthenticationRequired
    ):
        _check_cluster(s, req)


def test_check_cluster_correct_key_accepted():
    s = make_settings(cluster_key="real-secret")
    req = Request(_scope(headers=[(b"x-cluster-key", b"real-secret")]))
    assert _check_cluster(s, req) is None  # no exception == allowed
