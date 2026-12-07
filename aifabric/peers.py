"""Peer registry — the decentralized replacement for a hub's node monitor.

Every node knows: itself (``self``) plus any other node it has learned about
(seed peers from config, plus peers it discovered via gossip/announce). This
registry is the single source of truth for *who is reachable and can serve what
class of workload*. Routing asks it for ordered candidates; the announcement
handler feeds it new peers; a background task prunes stale ones.

Lookups are by ``node_id`` (stable). A short ``label`` ("self", a peer name, or
a node_id) is resolved to a node_id for graceful error messages.
"""

from __future__ import annotations

import ipaddress
import time
import uuid
from dataclasses import dataclass

from .config import PeerConfig, Settings


@dataclass
class PeerState:
    config: PeerConfig
    is_self: bool = False
    last_seen: float = 0.0
    down: bool = False
    down_until: float = 0.0
    failures: int = 0
    probed: bool = False
    # last known GPU snapshot (from /metrics probe)
    gpu_util: float | None = None
    vram_used_pct: float | None = None

    def stale(self, ttl: float, now: float) -> bool:
        return self.last_seen > 0 and (now - self.last_seen) > ttl

    def mark_failed(self, backoff_s: float = 30.0, now: float = 0.0):
        now = now or time.time()
        self.failures += 1
        self.down = True
        self.down_until = now + backoff_s

    def recover(self):
        self.down = False
        self.down_until = 0.0
        self.failures = 0

    def is_available(self, ttl: float, now: float | None = None) -> bool:
        now = now or time.time()
        if self.stale(ttl, now):
            return False
        if self.down and now < self.down_until:
            # Still within the backoff window after a failure — keep it quiet so
            # we don't hammer a node we just saw fall over.
            return False
        # Backoff is temporal: once it expires the node is a retry candidate again
        # (down_until passes). No separate recover() call is needed to come back.
        if not self.probed:
            # Unknown health — trust config unless explicitly suppressed.
            return self.config.assume_available_when_unknown
        return True


def _valid_peer_address(address: str) -> bool:
    """A peer's announced address must be safe to dial back later.

    Block loopback, link-local (includes the 169.254.169.254 metadata address),
    unspecified, multicast and reserved ranges — an attacker-sent announce must
    not pivot the router into an internal/metadata endpoint (SSRF). Private
    RFC-1918, CGNAT 100.64.0.0/10 (Tailscale) and ULA IPv6 stay allowed, since
    those are legitimate mesh ranges. Hostnames are allowed if clean.
    """
    if not address or any(ch in address for ch in ("/", "\\", "@", " ")) or "://" in address:
        return False
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        # Not a bare IP literal: must be a clean hostname (no port/scheme hack).
        if ":" in address:
            return False
        return all(ch.isalnum() or ch in ".-" for ch in address)
    return not (
        ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved
    )


class PeerRegistry:
    """In-memory, thread-unsafe-by-default registry. Guard all mutations with the
    caller's lock (the app uses a single asyncio.Lock around periodic work)."""

    def __init__(self, settings: Settings):
        self.self_id = settings.self.node_id or uuid.uuid4().hex
        self.settings = settings
        self._peers: dict[str, PeerState] = {}
        self._label_index: dict[str, str] = {}  # label (self/name/node_id) -> node_id
        self._bootstrap(settings)

    # ------------------------------------------------------------- bootstrap
    def _bootstrap(self, settings: Settings) -> None:
        now = time.time()
        # self
        self_node = settings.self.model_copy(deep=True)
        self_node.node_id = self.self_id
        self._peers[self.self_id] = PeerState(self_node, is_self=True, last_seen=now, probed=False)
        self._label_index["self"] = self.self_id
        if self_node.name:
            self._label_index[self_node.name] = self.self_id
        # seed peers
        for p in settings.peers:
            self._add_known(p, now=now)

    def _add_known(self, config: PeerConfig, now: float, last_seen: float | None = None) -> bool:
        """Insert or refresh a known peer. Returns True if it was a new peer."""
        c = config.model_copy(deep=True)
        node_id = c.node_id or uuid.uuid4().hex
        c.node_id = node_id
        state = self._peers.get(node_id)
        is_new = state is None
        if state is None:
            last_seen = now if last_seen is None else last_seen
            state = PeerState(c, last_seen=last_seen, probed=last_seen > 0)
            self._peers[node_id] = state
        else:
            # refresh reachable fields, keep authoritative address/ports
            state.config = c
            state.last_seen = now
        if c.name:
            self._label_index[c.name] = node_id
        self._label_index[node_id] = node_id
        return is_new

    # ------------------------------------------------------------- resolution
    def resolve(self, label: str) -> str | None:
        """Resolve "self", a node_id, or a peer name to a node_id."""
        if label in self._label_index:
            return self._label_index[label]
        return label if label in self._peers else None

    def get(self, node_id: str) -> PeerState | None:
        return self._peers.get(node_id)

    def self_state(self) -> PeerState:
        return self._peers[self.self_id]

    # ------------------------------------------------------------- discovery
    def merge_announce(self, payload: dict, now: float) -> str | None:
        """Merge an announced peer. Returns the resulting node_id or None if the
        payload is malformed. Announced peers always look alive (just heard from)."""
        address = payload.get("address")
        if not _valid_peer_address(address):
            return None
        node_id = payload.get("node_id") or uuid.uuid4().hex
        try:
            received = PeerConfig(
                node_id=node_id,
                name=payload.get("name", ""),
                address=address,
                gateway_port=int(payload.get("gateway_port", 4000)),
                ollama_port=int(payload.get("ollama_port", 11434)),
                metrics_port=int(payload.get("metrics_port", 9888)),
                role=payload.get("role"),
                models=payload.get("models", {}),
                kind=payload.get("kind", "ollama"),
            )
        except Exception:
            return None
        self._add_known(received, now=now)
        return node_id

    def prune_expired(self, ttl: float, now: float) -> list[str]:
        """Drop peers (never self) older than ttl. Returns removed node_ids."""
        removed = [
            nid for nid, s in self._peers.items() if nid != self.self_id and s.stale(ttl, now)
        ]
        for nid in removed:
            del self._peers[nid]
        return removed

    # ------------------------------------------------------------- health
    def mark_failed(self, label: str, backoff_s: float = 30.0, now: float = 0.0):
        node_id = self.resolve(label)
        if node_id:
            state = self._peers.get(node_id)
            if state:
                state.mark_failed(backoff_s, now)

    def mark_ok(self, label: str):
        node_id = self.resolve(label)
        if node_id:
            state = self._peers.get(node_id)
            if state:
                state.recover()

    def update_gpu(self, label: str, gpu_util: float | None, vram_used_pct: float | None):
        node_id = self.resolve(label) or self.self_id
        state = self._peers.get(node_id)
        if state:
            state.gpu_util = gpu_util
            state.vram_used_pct = vram_used_pct
            state.probed = True

    # ------------------------------------------------------------- selection
    def candidates(self, capability: str, include_self: bool = True) -> list[PeerState]:
        """Peers (optionally including self) that can serve `capability`, ordered
        by health then by least-busy GPU. Callers decide whether self is first."""
        now = time.time()
        pickable = []
        for nid, s in self._peers.items():
            if nid == self.self_id and not include_self:
                continue
            model = getattr(s.config.models, capability, "") or ""
            if not model:
                continue
            if not s.is_available(self.settings.discovery.peer_ttl_s, now):
                continue
            pickable.append(s)
        # available first, then least-loaded VRAM, then lowest util, then name
        pickable.sort(
            key=lambda s: (
                0 if not s.down else 1,
                s.vram_used_pct if s.vram_used_pct is not None else 10**9,
                s.gpu_util if s.gpu_util is not None else 10**9,
                s.config.name,
            )
        )
        return pickable

    # ------------------------------------------------------------- snapshot
    def snapshot(self, now: float | None = None) -> list[dict]:
        """Safe peer list for the /v1/peers endpoint — never includes cluster_key
        or API keys, and never exposes the origin's own private details."""
        now = now or time.time()
        out = []
        for nid, s in self._peers.items():
            c = s.config
            if nid == self.self_id:
                continue
            out.append(
                {
                    "node_id": nid,
                    "name": c.name,
                    "address": c.address,
                    "gateway_port": c.gateway_port,
                    "ollama_port": c.ollama_port,
                    "metrics_port": c.metrics_port,
                    "role": c.role,
                    "kind": c.kind,
                    "available": s.is_available(self.settings.discovery.peer_ttl_s, now),
                    "gpu_util": s.gpu_util,
                    "vram_used_pct": s.vram_used_pct,
                    "models": c.models.model_dump(exclude_none=True),
                }
            )
        return out
