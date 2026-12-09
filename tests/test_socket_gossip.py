"""Two independent gateways discover each other over real sockets.

Each gateway is a real uvicorn process on its own port, configured with the
other as a seed peer. Discovery runs with maintenance enabled, so the actual
announce loop and /v1/announce handler are exercised rather than registry
methods. The fake model metadata is local test data; no Ollama or GPU is
involved.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import threading
import time
from collections.abc import Iterator
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI

from aifabric.app import create_app
from aifabric.config import (
    DiscoveryConfig,
    GatewayConfig,
    Models,
    PeerConfig,
    Settings,
)

CLUSTER_KEY = "test-cluster-key"


class _FakeGpu:
    async def snapshot(self) -> None:
        return None

    async def is_busy(self) -> bool:
        return False


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _Server:
    def __init__(self, app: FastAPI, port: int) -> None:
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            access_log=False,
            lifespan="on",
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.port = port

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

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(10)
        if self.thread.is_alive():
            raise RuntimeError("uvicorn did not stop within 10s")


@contextlib.contextmanager
def serve(app: FastAPI, port: int) -> Iterator[_Server]:
    server = _Server(app, port)
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _settings(
    *,
    node_id: str,
    name: str,
    port: int,
    peer_id: str,
    peer_name: str,
    peer_port: int,
) -> Settings:
    return Settings(
        gateway=GatewayConfig(bind_host="127.0.0.1", port=port),
        self=PeerConfig(
            name=name,
            node_id=node_id,
            address="127.0.0.1",
            gateway_port=port,
            models=Models(default=f"{node_id}-model"),
            cluster_key=CLUSTER_KEY,
        ),
        peers=[
            PeerConfig(
                name=peer_name,
                node_id=peer_id,
                address="127.0.0.1",
                gateway_port=peer_port,
                models=Models(default=f"{peer_id}-model"),
            )
        ],
        discovery=DiscoveryConfig(
            mode="gossip",
            announce_interval_s=0.2,
            peer_ttl_s=10.0,
            max_peers=8,
        ),
    )


async def _peers(client: httpx.AsyncClient, key: str) -> dict[str, Any]:
    response = await client.get("/v1/peers", headers={"x-cluster-key": key})
    assert response.status_code == 200, response.text
    return response.json()


async def _wait_for_peer(client: httpx.AsyncClient, node_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + 8.0
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = await _peers(client, CLUSTER_KEY)
        if any(p["node_id"] == node_id for p in last["peers"]):
            return last
        await asyncio.sleep(0.1)
    raise AssertionError(f"{node_id} not discovered within 8s; last={last!r}")


async def test_two_gateways_discover_each_other() -> None:
    port_a, port_b = _free_port(), _free_port()
    app_a = create_app(
        _settings(
            node_id="AAA",
            name="node-a",
            port=port_a,
            peer_id="BBB",
            peer_name="node-b",
            peer_port=port_b,
        ),
        gpu_monitor=_FakeGpu(),
        maintenance=True,
    )
    app_b = create_app(
        _settings(
            node_id="BBB",
            name="node-b",
            port=port_b,
            peer_id="AAA",
            peer_name="node-a",
            peer_port=port_a,
        ),
        gpu_monitor=_FakeGpu(),
        maintenance=True,
    )
    with serve(app_a, port_a) as server_a, serve(app_b, port_b) as server_b:
        async with (
            httpx.AsyncClient(trust_env=False, base_url=server_a.url, timeout=5.0) as client_a,
            httpx.AsyncClient(trust_env=False, base_url=server_b.url, timeout=5.0) as client_b,
        ):
            peers_a = await _wait_for_peer(client_a, "BBB")
            peers_b = await _wait_for_peer(client_b, "AAA")
            assert peers_a["node_id"] == "AAA"
            assert peers_b["node_id"] == "BBB"
            peer_b = next(p for p in peers_a["peers"] if p["node_id"] == "BBB")
            peer_a = next(p for p in peers_b["peers"] if p["node_id"] == "AAA")
            assert peer_b["available"] is True
            assert peer_a["available"] is True

            denied = await client_a.get("/v1/peers", headers={"x-cluster-key": "wrong"})
            assert denied.status_code in (401, 403), denied.text
            unknown = await client_a.post(
                "/v1/announce",
                json={"node_id": "CCC", "name": "node-c", "address": "127.0.0.1"},
            )
            assert unknown.status_code in (401, 403), unknown.text
