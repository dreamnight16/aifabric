"""peers 模块测试: 引导、解析、announce 合并、TTL 过期、健康回退、能力排序、快照。"""

import time

from aifabric.config import Models, PeerConfig, Settings
from aifabric.peers import PeerRegistry


def make_settings():
    selfcfg = PeerConfig(
        name="node-a",
        node_id="AAA",
        address="127.0.0.1",
        models=Models(default="qwen3.5:9b", reasoning="deepseek-r1:14b"),
    )
    peer = PeerConfig(
        name="node-b",
        node_id="BBB",
        address="100.1.2.3",
        models=Models(simple="qwen3.5:4b", default="qwen3.5:9b"),
    )
    return Settings(self=selfcfg, peers=[peer])


def test_bootstrap_self_and_seed():
    r = PeerRegistry(make_settings())
    assert r.self_id == "AAA"
    assert len(r._peers) == 2
    assert "BBB" in r._peers


def test_resolve_by_id_name_and_self():
    r = PeerRegistry(make_settings())
    assert r.resolve("AAA") == "AAA"
    assert r.resolve("self") == "AAA"
    assert r.resolve("node-b") == "BBB"
    assert r.resolve("missing") is None


def test_merge_announce_adds_new_peer():
    r = PeerRegistry(make_settings())
    nid = r.merge_announce(
        {"node_id": "CCC", "name": "newnode", "address": "100.1.2.3", "models": {"simple": "x:1b"}},
        time.time(),
    )
    assert nid == "CCC"
    assert "CCC" in r._peers
    assert r.get("CCC").config.models.simple == "x:1b"
    # announced peers are treated as alive for the ttl window
    assert r.get("CCC").is_available(r.settings.discovery.peer_ttl_s, time.time())


def test_merge_announce_malformed_returns_none():
    r = PeerRegistry(make_settings())
    assert r.merge_announce({"name": "noaddress"}, time.time()) is None


def test_prune_expired_not_self():
    r = PeerRegistry(make_settings())
    # age the seed peer beyond ttl
    r.get("BBB").last_seen = time.time() - r.settings.discovery.peer_ttl_s - 10
    removed = r.prune_expired(r.settings.discovery.peer_ttl_s, time.time())
    assert "BBB" in removed
    assert "AAA" in r._peers  # never evict self


def test_mark_failed_then_backoff():
    r = PeerRegistry(make_settings())
    now = time.time()
    r.mark_failed("BBB", backoff_s=30, now=now)
    assert r.get("BBB").is_available(r.settings.discovery.peer_ttl_s, now) is False
    assert r.get("BBB").is_available(r.settings.discovery.peer_ttl_s, now + 60) is True


def test_mark_failed_resolves_label():
    r = PeerRegistry(make_settings())
    r.mark_failed("self")
    assert r.self_state().down is True


def test_candidates_filters_by_capability_and_include_self():
    r = PeerRegistry(make_settings())
    # only node-b declares 'simple'
    simple = r.candidates("simple", include_self=False)
    assert [s.config.node_id for s in simple] == ["BBB"]
    # self declares 'reasoning'
    reason = r.candidates("reasoning", include_self=False)
    assert reason == []
    # include_self pulls self in for reasoning
    self_reason = [s for s in r.candidates("reasoning", include_self=True) if s.is_self]
    assert len(self_reason) == 1


def test_candidates_sorts_least_busy_first():
    r = PeerRegistry(make_settings())
    # inject gpu readings (empty vram = least busy goes first)
    r.get("BBB").vram_used_pct = 90.0
    r.get("BBB").gpu_util = 90.0
    r.get("BBB").probed = True
    others = r.candidates("default", include_self=False)
    assert others[0].config.node_id == "BBB"


def test_snapshot_excludes_self_and_secrets():
    r = PeerRegistry(make_settings())
    snap = r.snapshot()
    for peer in snap:
        assert peer["node_id"] != "AAA"  # no self
        assert "cluster_key" not in peer  # no secret
        assert "api_key" not in peer
        assert set(peer) <= {
            "node_id",
            "name",
            "address",
            "gateway_port",
            "ollama_port",
            "metrics_port",
            "role",
            "kind",
            "available",
            "gpu_util",
            "vram_used_pct",
            "models",
        }
