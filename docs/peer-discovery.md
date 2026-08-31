# Peer Discovery

This document describes how aifabric discovers, tracks, and expires peers — the
`PeerRegistry`, the `/v1/announce` and `/v1/peers` wire protocol, and the
operational recipes for growing a cluster and bootstrapping a closed network.

aifabric is a decentralized mesh: there is no coordinator. Each node is a
symmetric peer that runs a local Ollama backend, advertises its own GPU state
via a node-agent, and routes requests either to itself or to any known peer.
Discovery is the gossip glue that lets the mesh stay in agreement without any
single point of failure.

> **Implementation status.** The *shipped* `PeerRegistry` (peers.py) is the
> simpler model this document describes in §6–§7: an announce body merged into a
> dict, TTL expiry via `peer_ttl_s`, and a `/v1/peers` snapshot that reports a
> boolean `available`. Sections §1–§5 sketch an **aspirational** richer protocol
> — `schema_version`, monotonic `generation` counters with a last-writer-wins
> guard, and an `alive`/`stale`/`cooldown` health taxonomy — that is **not yet
> implemented**. Treat §1–§5 as design intent, not as a description of the code
> you can call today. Where the two conflict, the code wins.

---

## 1. The PeerRegistry

The `PeerRegistry` lives in the gateway process and is the single source of
truth for which peers are currently eligible to receive traffic. It is a
`dict[node_id -> PeerRecord]` with a coarse-grained lock, because the gateway's
announce loop and the request-routing hot path touch it concurrently.

### 1.1 PeerRecord

A `PeerRecord` is the authoritative snapshot of a node as last reported by its
own announce daemon. It is an immutable value object — every update creates a
new record rather than mutating the old one (see the immutability convention).

```python
@dataclass(frozen=True)
class PeerRecord:
    # Schematic of the shipped `PeerState` (see peers.py); field names match the
    # real registry rather than an older internal model.
    node_id: str                 # stable, unique, non-reassignable identity
    address: str                 # externally routable host other nodes reach us on
    ollama_port: int             # port the peer's local Ollama inference listens on
    gateway_port: int            # the peer's gateway/API port
    metrics_port: int            # the peer's node-agent metrics port
    role: str                    # free-form soft hint, not authoritative
    cluster_key: str             # opaque token, never logged or echoed
    last_seen: float             # local recv epoch (gossip/announce arrival time)
    probed: bool                 # health known (via /metrics) vs assumed-from-config
    gpu_util: float | None       # last known GPU utilization, if probed
    vram_used_pct: float | None  # last known VRAM usage, if probed
    models: tuple[str, ...]      # model names this node can serve
    ttl: float                   # expires when now - last_seen > ttl
    down: bool                   # quarantined after a recent failure
    down_until: float            # releases from quarantine at this epoch
    failures: int                # consecutive probe/route failures
```

### 1.2 Registry operations

| Operation | Behavior |
|-----------|----------|
| `upsert(record)` | Inserts or replaces the record for a node, subject to the generation guard (§3.4). Touches `last_seen`. |
| `get(node_id)` | Returns the current record, or `None`. |
| `all()` | Returns a snapshot list of all records that are not stale. |
| `alive(now)` | Filters `all()` down to records where `now - last_seen <= ttl` **and** `now >= cooldown_until`. |
| `alive_excluding(node_id)` | `alive()` minus a specific node. Used for failover fan-out. |
| `mark_failed(node_id, now)` | Increments `failures`, sets `down` and `down_until = now + backoff` so routing skips it. |
| `prune_expired(ttl, now)` | Drops records (never self) older than `ttl`. |
| `merge_announce(payload, now)` | Inserts or refreshes a peer from an announce body; touches `last_seen`. |

`alive(now)` is the only view routing consults. Stale or quarantined peers are
invisible to routing even though they may still be listed in `/v1/peers` (see
§3.6 for how the two differ).

### 1.3 Expiry model

A node is considered **stale** once `now - last_seen > peer_ttl_s`. The
registry does not synchronously erase it at that instant — it keeps the record
so `/v1/peers` can still show it as degraded/expired, then `prune()` removes it
after a grace window. Two independent clocks are reason enough to expire:

1. The node's own announce interval is longer than the TTL.
2. The gateway loses the NodeAgent (crash, network partition).

Both are self-healing: the next acceptable announce re-inserts the node
automatically.

### 1.4 Cooldown / backoff

When a node is observed failing a request, `PeerRegistry.mark_failed` quarantines
it: `down` is set and `down_until = now + backoff` (a fixed ~30 s backoff, not a
config knob). While quarantined the record is still present but excluded from
`is_available`, so the mesh does not immediately hammer a node that just failed.
The window is **temporal**: once `down_until` passes the node is a retry
candidate again with no manual intervention — no separate recover call is needed.

### 1.5 Liveness

Liveness is driven by **announce refresh**, not a dedicated heartbeat probe: each
node pushes its self-report every `discovery.announce_interval_s`, and
`prune_expired` drops anything not refreshed within `discovery.peer_ttl_s`. If a
peer is only known by address (unknown health) and `discovery.probe_fallback` is
on, the router probes that peer's `:9888/metrics` once to learn its GPU and
confirm it is alive. A missing announce plus an expired TTL is the "peer down"
signal; the next acceptable announce re-inserts it automatically.

---

## 2. Wire Protocol: `/v1/announce`

Every node's router maintenance loop (in `aifabric serve`) pushes its own
self-report to each seed peer (and any `discovery.broadcast_to` target) via
`POST /v1/announce`. Any node also exposes the same `/v1/announce` endpoint to
**receive** a peer's self-report — so a brand-new node learns about you the
moment you introduce it, and you learn about it the moment it announces.

### 2.1 Request

`POST {:9888}/v1/announce` (node-agent target) — authenticated with the
`cluster_key`.

`POST {:4000}/v1/announce` (gateway target) — same payload semantics, used for
local bootstrap and for a peer pushing to the gateway directly.

Headers:

```
X-Cluster-Key: <cluster_key>
Content-Type: application/json
```

> **Code reality.** In the shipped code only the **gateway** (`:4000`) serves
> `/v1/announce` and `/v1/peers`; the node-agent (`:9888`) serves only `/metrics`
> and `/health`. Auth is the `X-Cluster-Key` header (not `Authorization: Bearer`),
> and a successful announce returns `200 {"ok": true, ...}`, never `202`. The
> richer `generation`/`schema_version` envelope below is design intent, not yet
> implemented — the code's `merge_announce` accepts a flat JSON body.

Body (the **AnnouncePayload**, `schema_version = 1`):

```json
{
  "schema_version": 1,
  "self": {
    "node_id": "node-b",
    "address": "peers.example.net",
    "gateway_port": 4000,
    "ollama_port": 11434,
    "metrics_port": 9888,
    "role": "peer",
    "cluster_key": "replicated-secret"
  },
  "generation": 7,
  "gpu": {
    "kind": "cuda",
    "memory_gb": 24.0,
    "flops_tflops": 140.0,
    "healthy": true
  },
  "models": ["llama3.1:8b", "qwen2.5:14b"],
  "announced_at": 1760000000.123
}
```

| Field | Type | Meaning |
|-------|------|---------|
| `schema_version` | int | Protocol version. Receivers MUST reject payloads with a version they do not support. The current version is `1`. |
| `self.node_id` | str | Stable node identity (usually the node hostname or a public key fingerprint). |
| `self.address` | str | The host other nodes should use to reach this node. |
| `self.ollama_port` | int | Ollama inferencing port on this node. |
| `self.gateway_port` | int | API/gateway port on this node. |
| `self.metrics_port` | int | Node-agent metrics/health port on this node. |
| `self.role` | str | `"peer"`, `"gateway"`, or `"seed"`. |
| `self.cluster_key` | str | Cluster/shared-secret token. |
| `generation` | int | Monotonic per-node counter, used to reject stale frames (see §3.4). |
| `gpu` | object | GPU capability snapshot (see architecture.md §4.4). Optional for CPU-only nodes. |
| `models` | array | Model names this node serves. |
| `announced_at` | float | Unix epoch the sender generated this payload. |

### 2.2 Response

On success the aspirational receiver returns `202 Accepted` (not `200`) to signal
*accepted for processing, reconciled asynchronously*. The **shipped** gateway
returns the simpler `200 {"ok": true, "node_id": "...", "self_id": "..."}` — the
node_id is spliced in synchronously and no `generation` field is echoed today.

```
HTTP/1.1 202 Accepted        (aspirational)
Content-Type: application/json

{ "ok": true, "node_id": "node-b", "generation": 7, "received": 1760000001.000 }
```

On validation or authentication failure:

| Status | Meaning |
|--------|---------|
| `401 Unauthorized` | Missing/invalid `X-Cluster-Key` — the `cluster_key` did not match, or a non-loopback gateway has no `api_key` configured. |
| `400 Bad Request` | `schema_version` unsupported, or required field missing / malformed. |
| `409 Conflict` | `node_id` mismatch with a cluster member that already asserted a different identity. |

### 2.3 No-payload registration

The same endpoint, called with an empty JSON object `{}`, is a **probe**:
the receiver replies with its current view of `self` so a new node can learn the
cluster's seed by asking an existing node "who are you?" This is how a fresh
peer bootstraps without a hardcoded seed (see §5).

---

## 3. Wire Protocol: `/v1/peers`

The `GET /v1/peers` endpoint returns the registry snapshot. It is read-only and
is how a new node, or a stale node that lost state, refreshes its view of the
cluster.

### 3.1 Response

`GET /v1/peers` — authenticated with the `cluster_key` for any non-loopback
bind.

```json
{
  "schema_version": 1,
  "generation": 12,
  "as_of": 1760000001.000,
  "self": {
    "node_id": "node-a",
    "address": "peers.example.net",
    "gateway_port": 4000
  },
  "peers": [
    {
      "node_id": "node-b",
      "address": "peers.example.net",
      "gateway_port": 4000,
      "ollama_port": 11434,
      "metrics_port": 9888,
      "role": "peer",
      "schema_version": 1,
      "generation": 7,
      "gpu": { "kind": "cuda", "memory_gb": 24.0, "healthy": true },
      "models": ["llama3.1:8b"],
      "last_seen": 1760000000.900,
      "status": "alive",
      "ttl_remaining_s": 59.9,
      "cooldown_remaining_s": 0.0
    }
  ]
}
```

| Field | Type | Meaning |
|-------|------|---------|
| `schema_version` | int | Protocol version of the envelope. |
| `generation` | int | Monotonic cluster counter — incremented on any membership change, so a client can cheaply detect "did anything change since my last poll?". |
| `as_of` | float | Server-side snapshot time. |
| `self` | object | The serving node's own identity, so a peer can reconcile its own advertised address/role. |
| `peers` | array | All records the registry holds. |
| `peers[].status` | string | `"alive"`, `"stale"`, or `"cooldown"`. |
| `peers[].ttl_remaining_s` | float | `ttl - (now - last_seen)` — how long until this record expires, given no refresh. |
| `peers[].cooldown_remaining_s` | float | `max(0, cooldown_until - now)` — how long until this node leaves quarantine. |

### 3.2 Semantics of `status`

- `alive` — within TTL and not in cooldown. Eligible for routing.
- `stale` — beyond TTL but still within the prune grace window. Not eligible for
  routing, still listed so operators can see it may be coming back.
- `cooldown` — within TTL but quarantined by `node_down_cooldown`. Not eligible
  for routing.

Routing only ever uses `alive` peers. `stale` and `cooldown` are operational
visibility, not routing eligibility.

### 3.3 What the gateway and node-agent each expose

| Endpoint | Port | Purpose |
|----------|------|---------|
| `GET /v1/peers` | gateway `:4000` | Cluster-wide registry snapshot for clients/operators (`X-Cluster-Key`). |
| `POST /v1/announce` | gateway `:4000` | Ingest a peer self-report (`X-Cluster-Key`); returns `200`. |
| `GET /health` | node-agent `:9888` | Liveness probe; used by peers to confirm a node is up. |
| `GET /metrics` | node-agent `:9888` | Per-node telemetry JSON (GPU util/VRAM, models); `X-Cluster-Key`-gated. |

The node-agent is the **probe target**: peers fetch its `/metrics` (and `/health`)
for capacity/liveness. The gateway is both the client-facing component (serves the
OpenAI-compatible API) and the wire-facing one (the `:9888`-hosted `/v1/announce`
and `/v1/peers` described above do **not** exist on the node-agent today — they
are served by the gateway on `:4000`). A single node runs both, so a node's
`gateway_port` and `metrics_port` are independent.

### 3.4 Generation (`gen`) and stale-announce rejection

Each node increments its own `generation` counter whenever its physical or
advertised state changes (new model pulled, GPU state changed, address changed,
role changed). The listener keeps the last accepted generation per `node_id` and
applies a **last-writer-wins with a generation guard**:

```
Accept an announce IFF:
  (a) node_id is new, OR
  (b) announce.generation >= peer.generation, OR
  (c) announce.generation < peer.generation
      AND (now - peer.last_seen) > peer.ttl        # stale record, replace it
```

This prevents a delayed or reordered frame from clobbering a newer one. Because
frames can arrive out of order over the network and peers gossip
asynchronously, the generation number — not the arrival time — decides which
self-report is authoritative. Any frame carrying `generation < stored` is
dropped with an `ignored` flag (still `202`, so the sender knows it was received
and does not retry in a panic loop). A short-circuit `204 No Content` may be
returned instead of `202` when the frame is a duplicate, to save bandwidth.

### 3.5 TTL and the two clocks

`peer_ttl_s` (config `discovery.peer_ttl_s`) controls how long a record is
trusted without refresh. There are two timestamps in the record:

- `last_seen` — *local* receive time. This is what TTL is computed against, so
  a network hiccup on the listener side is reflected immediately.
- `announced_at` — the *sender's* send time, kept for diagnostics and clock-skew
  heuristics. It is never used for expiry.

Every valid announce refreshes `last_seen = now`. Heartbeat successes also
refresh `last_seen` without a full announce.

**Rule of thumb:** keep `announce_interval_s` comfortably below
`peer_ttl_s` (e.g. announce every 30 s, TTL 300 s — the shipped default). If
`announce_interval_s` ever exceeds `peer_ttl_s` the node will oscillate in and
out of the registry.

### 3.6 Registry vs `/v1/peers` listing

These are deliberately different so operators can diagnose:

- The **registry** (`alive()`) is the small, routing-eligible subset.
- **`/v1/peers`** is the larger, diagnostic superset: it includes `stale` and
  `cooldown` records, plus `ttl_remaining_s` and `cooldown_remaining_s` so a
  human (or a UI) can see *why* a node is not being routed to.

---

## 4. Adding a Third Peer

Growth is additive and decentralized. Suppose a cluster already has two nodes,
`node-a` and `node-b`, both already announcing to each other. Adding `node-c`
requires no change to `node-a` or `node-b` beyond their existing
`discovery.max_peers` and `discovery.announce_interval_s` — the new node joins
and is picked up automatically by gossip.

### 4.1 Configure `node-c`

```yaml
# examples/config.example.yaml  (adapted for node-c)

gateway:
  bind_host: 127.0.0.1        # MUST be 127.0.0.1 (or a loopback alias) unless api_key is set
  port: 4000
  api_key: ""                 # REQUIRED if bind_host is not loopback; see Security below
  cors_origins: ["*"]
  extra_system_prompt: ""

self:
  node_id: "node-c"
  address: "peers.example.net"         # externally routable address
  gateway_port: 4000                   # this node's own router/OpenAI port
  ollama_port: 11434                   # this node's own Ollama port
  cluster_key: "replicated-secret"     # must match every other node

peers:
  - node_id: "node-a"
    address: "peers.example.net"
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    role: "peer"
    cluster_key: "replicated-secret"
  - node_id: "node-b"
    address: "peers.example.net"
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    role: "peer"
    cluster_key: "replicated-secret"

discovery:
  mode: "gossip"              # this node actively gossips outward
  announce_interval_s: 30
  peer_ttl_s: 300
  max_peers: 32
  broadcast_to: []          # extra announce targets as "host:port"; empty = none
```

### 4.2 Bring it up

```bash
# 1. Ensure Ollama serves the models it intends to offer.
ollama pull llama3.1:8b

# 2. Start the node-agent (per-node telemetry daemon)
aifabric agent --config ./config.example.yaml

# 3. Start the gateway/router
aifabric serve --config ./config.example.yaml
```

On the first `announce_interval_s` tick (≤30 s), `node-c` pushes its
self-report to `node-a` and `node-b`. Both upsert it. On node-c's first
`GET /v1/peers` pull it also receives `node-a`'s `self` and the full cluster
view. Within one interval, all three nodes agree on a three-node mesh with no
coordinator.

### 4.3 Verify

```bash
# From node-c — should list node-a and node-b as "alive"
aifabric peers

# From node-a — should now list node-c
curl -H "Authorization: Bearer replicated-secret" \
     http://127.0.0.1:4000/v1/peers
```

### 4.4 Why only node-c's config changes

Because announce/peers are peer-to-peer, the mesh self-heals by gossip. The
only hard constraint on existing nodes is that `discovery.max_peers` be large
enough to hold the new member. Nodes are symmetric: there is no roster file to
edit centrally.

### 4.5 Static aliases in `peers[]`

The optional static entries in `peers[]` form a **static alias registry**, an
alternative to full announce for nodes that are trusted, long-lived, and on a
stable address. A node can list another node here so that even before the first
announce arrives — or if announce traffic is briefly lost — the mesh still knows
the address to probe. `role` is optional and defaults to `"peer"`. You generally
want to keep only a handful of *seed* nodes here (see §5), not every node.

```yaml
peers:
  - node_id: "node-seed"
    address: "seed.example.net"
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    role: "seed"
```

Static entries in `peers[]` are reconcilable with announce records: `upsert` will
prefer the announce-derived record once it arrives, but keeps the static entry
as a fallback target for probing if the announce stops.

---

## 5. Bootstrapping a Closed Network

A **closed network** is a cluster with no membership gossip to the public
internet, and no well-known service. To bootstrap one you need a **seed** — a
handful of nodes that know about each other from the start and that everyone
else can be pointed at once.

### 5.1 Designate seeds

Pick 1 to 3 nodes as `seed` nodes. They must satisfy two properties:

1. They have a **stable, routable address** that will not change.
2. They are the **first** to run their announce daemon, and they announce to
   each other.

Only a node with `role: "seed"` (or the default local node, which has
`role: "seed"` implicitly on its own loopback) may be used as a bootstrap target
by an unrelated node.

### 5.2 The seed set announces first

Each seed sets its own `self.node_id` to its `node_id`, and its `peers[]` list
contains the other seeds. On startup the seeds announce to one another, forming the initial
skeleton:

```yaml
# seed-a config
self:
  node_id: "node-seed-a"
  address: "seed-a.example.net"
  gateway_port: 4000
  ollama_port: 11434
  cluster_key: "replicated-secret"

peers:
  - node_id: "node-seed-b"
    address: "seed-b.example.net"
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    role: "seed"
    cluster_key: "replicated-secret"
```

```yaml
# seed-b config
self:
  node_id: "node-seed-b"
  address: "seed-b.example.net"
  gateway_port: 4000
  ollama_port: 11434
  cluster_key: "replicated-secret"

peers:
  - node_id: "node-seed-a"
    address: "seed-a.example.net"
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    role: "seed"
    cluster_key: "replicated-secret"
```

### 5.3 Point a new node at the seed

A joining node only needs *one* seed address. Its `peers[]` can be minimal:

```yaml
self:
  node_id: "node-x"
  address: "node-x.example.net"
  gateway_port: 4000
  ollama_port: 11434
  cluster_key: "replicated-secret"

peers:
  - node_id: "node-seed-a"        # single seed entrypoint
    address: "seed-a.example.net"
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    role: "seed"
    cluster_key: "replicated-secret"

discovery:
  mode: "gossip"
  announce_interval_s: 30
  peer_ttl_s: 300
```

`node-x` does **not** need the full seed set. It pulls the cluster view from the
seed via `GET /v1/peers` (or the no-payload `/v1/announce` probe), and the seed
hands back the `self` identity plus all discovered peers. From then on `node-x`
announces directly to every peer it sees, not only to the seed, so the seed is a
crossing point, not a permanent hub.

### 5.4 Bootstrap sequence with a seed address

1. Seed(s) come up and announce to each other → skeleton formed.
2. `node-x` starts with `peers[]` listing one seed.
3. `node-x` `POST`s an announce to the seed (→ `202`).
4. `node-x` `GET /v1/peers` from the seed → learns the whole cluster + `self`.
5. `node-x` reconciles: inserts all `alive` peers into its registry.
6. All nodes announce to all newly known peers on subsequent ticks.
7. Every node converges to a full mesh within `2 × announce_interval_s`.

Because `node-x` uses the seed only as an entrypoint, the mesh remains
decentralized: once step 5 completes, `node-x` no longer routes through the seed
any more than through any other peer.

### 5.5 Closed-network prerequisites

- **Shared `cluster_key`.** Every node must carry the same `cluster_key`. This
  is the only gate on announce/peers. It is the *network identity*, not a user
  credential. Use a long random secret, and never log it.
- **Reachable addresses.** On a fan-out mesh the nodes need to reach each other's
  advertised ports. If the mesh spans a NAT or a private RFC-1918 range, the
  `address` must be the address the *others* can reach, not necessarily
  the node's own interface.
- **DNS or static IPs for seeds.** Seeds must resolve. They are the one piece of
  the network that cannot be discovered dynamically.
- **`discovery.max_peers` headroom.** Ensure every node's `max_peers` ≥ expected
  cluster size, and that `broadcast_to` (fan-out per announce) is ≤ a sane cap to
  avoid a thundering-herd on a large cluster.

> A closed network that never exposes itself to the internet should keep
> `gateway.bind_host: 127.0.0.1` on endpoints reached only over a private tunnel.
> If any `bind_host` is set to a non-loopback address, an `api_key` is required
> — see Security below.

---

## 6. Security Notes

- **`api_key` is mandatory for any non-loopback bind.** If `gateway.bind_host`
  is not `127.0.0.1` (or another loopback alias), the gateway will refuse to
  start without a non-empty `api_key`. Client requests to the OpenAI-compatible
  API must then carry `Authorization: Bearer <api_key>`.
- **`cluster_key` authenticates announce/peers.** Both `/v1/announce` and
  `/v1/peers` (on the gateway) require a matching `cluster_key` in the
  `X-Cluster-Key` header. A wrong or missing key is `401`.
- **Never commit secrets.** Ship `config.example.yaml` with placeholder values
  only. Real `api_key`/`cluster_key` values come from the environment or an
  out-of-band config that is git-ignored.
- **Cloud keys come only from env.** Provider credentials (e.g.
  `ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY`, `KIMI_API_KEY`) are read from the
  environment, never from the config file. See
  [`config-reference.md`](config-reference.md#cloud) for the provider model.
- **Defaults are loopback.** The binding default for both the gateway and the
  node-agent is `127.0.0.1`. Getting exposed to a shared network is an explicit,
  misconfigurable choice, not the out-of-the-box state.

---

## 7. Reference: Config Keys Affecting Discovery

| Config path | Default | Meaning |
|-------------|---------|---------|
| `self.node_id` | — | This node's stable `node_id`. |
| `self.address` | — | The address others use to reach this node. |
| `self.ollama_port` | `11434` | This node's Ollama port. |
| `self.cluster_key` | — | Shared-secret network token. |
| `discovery.mode` | `"gossip"` | `"gossip"` (self-reports to seeds/broadcast), `"both"` (gossip + static), or `"static"` (seed list only). |
| `discovery.announce_interval_s` | `30` | How often this node pushes its self-report. |
| `discovery.peer_ttl_s` | `300` | How long a record is trusted without refresh. |
| `discovery.max_peers` | `32` | Max peer records to retain. |
| `discovery.broadcast_to` | `[]` | Extra announce targets as `"host:port"` strings; empty = none. |
| `discovery.probe_fallback` | `true` | Probe an unknown peer's `/metrics` when its health is unknown. |
| `routing.max_hops` | `2` | Bound on peer-to-peer delegation depth. |
| `routing.timeout_s` | `30` | Overall per-request timeout. |
| `routing.rate_per_minute` | `0` | Per-client-IP request cap; `0` = disabled. |
| `peers[]` | `[]` | Static alias registry; `role` optional, defaults to `"peer"`. |

---

## 8. Troubleshooting Quick Reference

| Symptom | Likely cause |
|---------|--------------|
| Peer appears `stale` but the process is up | `announce_interval_s` ≥ `peer_ttl_s`, or node-agent is not running. |
| Peer appears `unavailable` | It failed a request recently and is in its backoff quarantine window. |
| `/v1/peers` returns `401` | Wrong or missing `cluster_key` on a non-loopback bind. |
| Gateway refuses to start | `bind_host` is non-loopback but `api_key` is empty. |
| `node-x` never learns the cluster | The seed is unreachable, or `node-x`'s `peers[]` lists the seed's wrong `gateway_port`. |
| `generation` frames ignored | A peer sent an older `generation` than the stored one (delayed/reordered frame). Not an error. |
| New node not picked up | `discovery.max_peers` on existing nodes is too small for the new member. |
