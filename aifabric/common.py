"""Shared constants and small helpers used across aifabric modules."""
from __future__ import annotations

# --- default GPU busy thresholds with hysteresis (per-node; per-peer overridable) ---
# "idle -> busy" requires util_high OR free-vram below the low bar;
# "busy -> idle" requires util below util_low AND free-vram above the high bar.
DEFAULT_GPU_THRESHOLD: dict[str, float] = {
    "util_high": 85.0,              # nvidia-smi utilization % at/above => busy
    "util_low": 60.0,               # below this (with VRAM clear) => not busy
    "free_vram_low_pct": 6.0,       # free VRAM % at/below => busy
    "free_vram_high_pct": 10.0,     # free VRAM % above (with util low) => clear
    "probe_interval_s": 5.0,
}

# --- peer discovery defaults ---
DEFAULT_DISCOVERY: dict[str, object] = {
    "mode": "gossip",              # static | gossip | both
    "announce_interval_s": 30.0,
    "peer_ttl_s": 300.0,           # forget a silent peer after this long
    "max_peers": 32,               # cap on registry size (bounded gossip)
    "probe_fallback": True,        # if a peer is unknown, probe its /metrics
}

# --- routing bounds (delegation depth + origin cloud fallback) ---
DEFAULT_MAX_HOPS = 2

# --- default listen port for the router surface ---
DEFAULT_SELF_PORT = 4000

LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
