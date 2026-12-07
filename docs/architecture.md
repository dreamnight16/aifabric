# AIFabric — Architecture

> Goal-level architecture for a **decentralized AI compute fabric** that is
> OpenAI-compatible. Every node is a symmetric peer: it runs local
> inference, advertises its own capacity, routes requests to itself or any
> peer, fails over among peers and then to cloud, and does all of this without
> any central coordinator.

This document describes the **intended design** of the system. Where the
implementation already exists, names are kept to the actual interfaces; where
behavior is a target, it is stated as a design goal so the implementation can
be measured against it. All addresses, model names, and topology below are
illustrative documentation-range values — replace them with your own.

---

## 1. What the system is

AIFabric treats every machine in the cluster as an equal citizen. There is no
"leader" node, no control-plane agent, and no central database of peers. The
two roles a node can play are the same role viewed from two sides:

- **Inference host** — the local Ollama engine plus the per-node telemetry
  daemon (`aifabric.agent.create_agent_app`, run via `aifabric agent`) whose `:9888/metrics`
  reports this node's live capacity to peers that probe it.
- **Router / gateway** — the OpenAI-compatible entry point
  (`aifabric serve`) that classifies an incoming request and chooses a target.

Because a node runs **both**, it can serve a request itself or forward it to
any peer that advertises a better fit. Symmetry is the key property: the
machines that have `9B`, `4B`, and reasoning models are the same machines that
make routing decisions about each other. There is no privileged node whose
failure stains the whole cluster.

### 1.1 Ports and endpoints (the fixed contract)

| Component | Port | Purpose |
|-----------|------|---------|
| Gateway | `:4000` | OpenAI-compatible API: `/v1/chat/completions`, `/v1/completions`, `/v1/models`, `/v1/metrics`, plus `/health`, `/status`, `/v1/peers`, `/v1/announce` |
| Node-agent | `:9888` | Per-node telemetry: `/metrics` (cluster-key-gated), `/health` (open) — a peer probes these for liveness/GPU |

### 1.2 Process model

```
            aifabric serve                 aifabric agent
   ┌─────────────────────────────┐       ┌──────────────────────────┐
   │ config → peers → gpu monitor │      │  GPU sampler (gpu.py)    │
   │ classify → routing → backends│      │  → :9888/metrics          │
   │ fallback → app (ASGI)        │       │  → :9888/health          │
   │  │  Ollama (local)  ◄───────┼───────┼─► local Ollama engine    │
   │  └─► peer gateways          │       │                          │
   └─────────────────────────────┘       └──────────────────────────┘
```

`aifabric serve` and `aifabric agent` are **separate processes** on the same
host. One can run without the other (a pure proxy runs `serve` only; a pure
contributor runs `agent` only), but a full symmetric peer runs both.

---

## 2. Topology — symmetric peers, no hub

```
          ┌────────── peer C ──────────┐
          │ serve  :4000               │
          │ agent  :9888               │
          │ models: 4B, 9B             │
          └──────────┬──▲──────────────┘
                     │  │ announce (gossip)
                     ▼  │
   ┌────────── peer A ──────────┐      ┌────────── peer B ──────────┐
   │ serve  :4000               │      │ serve  :4000               │
   │ agent  :9888               │      │ agent  :9888               │
   │ models: 4B, 9B, REASON     │◄────►│ models: 4B, 9B             │
   └──────────────┬─────────────┘      └──────────────┬─────────────┘
                  │  local Ollama                     │  local Ollama
                  ▼   (self-inference)                ▼   (self-inference)
```

Everything on every edge is symmetric: each arrow exists in both directions,
and no node receives privileged scheduling. Node A has a reasoning model, so
it is the preferred target for `REASONING` tasks — but that is a *capability*
declared by A's own agent and cached by other peers, not a role imposed by a
coordinator.

### 2.1 What "peer" means

A peer is any node that satisfies:

1. Is in the local **peer table** (seeded by `peers[]` in config, learned via
   announce gossip, or the node itself from `self.node_id`).
2. Has been seen recently, i.e. within `peer_ttl_s` of its last announce.
3. Is not inside its failure-backoff quarantine window.

A node that recently failed a request is quarantined by the registry's backoff
before being retried.

---

## 3. Discovery

Discovery is **layered and fully local** — no single authority. Each layer
either seeds the peer table or refreshes it. The peer table is a cache, never
a source of truth owned by another node.

### 3.1 Self

The node always knows itself. `self.node_id` defines the local identity; the
address and ports other nodes use to reach it are `self.address` /
`self.gateway_port` / `self.ollama_port`. This guarantees a node can always
route to itself even if it has never spoken to any other node.

### 3.2 Seed

`peers[]` in the YAML config is the bootstrap list:

```yaml
peers:
  - node_id: a
    address: 198.51.100.1
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    role: primary
    cluster_key: "<same-cluster-secret>"
  - node_id: b
    address: 198.51.100.2
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
```

Seeds give the first contact points. Nothing about a seed is authoritative
after the first exchange — seeds are only how a fresh node learns its way in.

### 3.3 Announce gossip

Each node's gateway maintenance loop periodically POSTs its own self-report —
its models, GPU utilization/free VRAM, and its address — to the `/v1/announce`
endpoint of every peer it knows (the seed `peers[]` and any `broadcast_to`
targets). The node-agent itself is pushed-to, not pushing: peers probe its
`:9888/metrics` for capacity. The **gateway** exposes `/v1/announce` so a peer
can publish toward it directly.

Two properties make this gossip rather than a registry:

- **Announcements are multicast to the local peer set**, bounded by
  `discovery.broadcast_to` and capped at `discovery.max_peers`. A node
  forwards what it heard, so knowledge fans out over the cluster.
- **The announce is a self-report, not a push to a d3abase.** The recipient
  only updates a local cache entry. It does *not* become a relay for other
  nodes' state.

Flow:

```
peer A (gateway) --- POST /v1/announce {id,addr,cap} --> peer B gateway
                                                        │ upsert local cache
peer B gateway --- forwards announce (bounded) -------> peer C
```

### 3.4 TTL

Each cache entry carries `last_seen`. Any entry older than `peer_ttl_s` is
dropped from the candidate set (it is no longer routed to, even if its
address is still in the config), preventing a dead peer from accumulating
"familiarity". `announce_interval_s` is how often a node re-announces, and
`peer_ttl_s` must be a small multiple of it so liveness is fresh.

### 3.5 Probe

Before a node promotes a peer to a candidate, it **probes** it:

- GET `:9888/health` → liveness.
- GET `:9888/metrics` (versioned JSON) → capacity snapshot, including GPU
  utilization and free VRAM percentage, and the list of models the peer
  actually serves.

A failed probe marks the peer down in the peer registry
(`PeerRegistry.mark_failed(node_id)`) and suppresses that peer for a backoff
window. The backoff prevents a flapping node from thrashing the candidate list.

---

## 4. The routing decision — made locally, on every node

`aifabric serve` takes a request and produces an **ordered target list**. The
decision is entirely local: it uses only this node's cached peer table, this
node's classifier, and this node's policy. There is no round-trip to ask a
scheduler elsewhere.

### 4.1 Sequence

```
request (OpenAI-compatible)
   │
   ▼
[1] classify  → TaskType(simple|coding|code_debug|reasoning|agent|general)
   │          (routing.classify_with_model: off by default; on = model pass)
   ▼
[2] local GPU check  → if this GPU is busy (gpu.is_busy), de-rank self
   ▼
[3] order targets → peer-similarity + capacity + model presence
   ▼
[4] cap by max_attempts / max_hops
   ▼
[5] run_stream / run_chat over `targets` (fallback.py)
   │     └─ commit-on-first-chunk
   ▼
response (SSE or JSON) to client
```

### 4.2 Ordering the candidate list

For a local node, the target list is constructed from, in order:

1. **Self** — if the local Ollama serves a model matching the task and the
   local GPU is not busy. Local is preferred because it is lowest-cost.
2. **Peers** — ranked by a scoring function that rewards:
   - a model that satisfies the classified `TaskType` (a reasoning model for
     `REASONING`/`CODE_DEBUG`),
   - high free VRAM / low utilization (from the versioned `/metrics`),
   - low observed latency / most recent heartbeat.
3. **Any peer with the requested model** as a softer match.
4. **Cloud** — `cloud.enabled`, injected in the order given by
   `cloud.order`, or via `cloud.delegate` (forward to a proxy that does its
   own routing).

`routing.max_attempts` bounds how many targets are tried; `routing.max_hops`
bounds how many gateways a request may be forwarded through (a hop counter in
the request prevents a forwarding loop).

### 4.3 Task-type model mapping (illustrative)

The classifier (`TaskType`) and the model each node serves drive the mapping.
Shadow capacities below are placeholders; a real deployment assigns them per
node's actual Ollama models:

| TaskType | Intent | Target model (shadow) |
|----------|--------|-----------------------|
| `simple` | quick factual / rename / typo | small model |
| `coding` | regular code work | mid-size model |
| `code_debug` | deep stack-trace / subtle bug | reasoning (mid-size) |
| `reasoning` | math / proof / graph / DP | reasoning model |
| `agent` | multi-step tool use | mid-size model |
| `general` | default | mid-size model |

The client can **override** heuristics with two non-standard request fields
(`schemas.py`): `task` (force a TaskType) and `prefer` (force a specific
target — e.g. a model name, `"backup"`, `"primary"`, `"4b"`). This is how a
"fourth router" or a test harness pins a decision deterministically.

### 4.4 Local GPU-aware de-ranking

`gpu.is_busy()` samples the local accelerator. It uses **hysteresis**
(separate high/low thresholds) so a busy/idle flip does not oscillate at the
boundary, and it only ever *de-ranks self*. It never sends load elsewhere on a
read failure — if sampling fails, the node assumes it is not busy and keeps
the request local rather than gratuitously offloading.

### 4.5 Bounded admission and backpressure

Admission is checked after auth, request validation and routing, and before
`run_chat` / `run_stream` touches a backend. It is off by default
(`routing.max_inflight: 0`). When enabled, at most `max_inflight` requests may
hold a slot in the gateway process; up to `max_waiters` more wait FIFO for a
slot, each for at most `queue_timeout_s`. A full wait queue returns
`503 server_busy`; an expired wait returns `503 queue_timeout`.

The slot belongs to the whole response, not to one backend attempt: a stream
holds it until the stream ends, the client disconnects, or the request is
cancelled; a non-stream response holds it until `run_chat` returns. The legacy
`/v1/completions` handler takes the same lease around its direct Ollama call.
Release is
idempotent and hands the slot directly to the oldest waiter, so a waiter never
has to race a new arrival. All state lives on the event loop; no global lock
serializes request handling.

The limit is **per gateway process**, not a cluster-wide quota. A gateway
dispatches a peer target directly to that peer's Ollama endpoint rather than
through the peer's gateway, so the receiving node's own `max_inflight` does not
apply to that call, and this gateway reserves no capacity on the peer. Use a
front proxy or per-deployment limits if you need a fabric-wide cap.

---

## 5. Commit-on-first-chunk failover

Streaming responses are the hard part. A client that has already received
`data: {...}` cannot be rewound, so once a byte of completion has been handed
over, aifabric **commits** to that target.

### 5.1 Non-streaming (`run_chat`)

The ordered target list is walked in order. A retryable transport failure
(`httpx.HTTPError`, `BackendError`, `OSError`) on a peer marks that
`node_key` failed and moves to the next candidate. A genuine bug in the
translation layer — a `ValueError`, a schema mismatch — is **not** treated as
"node down"; it propagates loudly (`→ 500`) because silently rerunning a bad
request on another node would mask the defect. If every candidate fails, the
client gets a `NoBackendAvailable` error.

### 5.2 Streaming (`run_stream`)

```
for target in targets:
    started = False
    try:
        stream = ollama_stream(target, ...) if target.kind == "ollama" \
            else cloud_stream(target, ...)
        async for chunk in stream:
            started = True
            yield chunk, target     # ← first chunk handed to client
        if not started:
            raise BackendError("stream ended without any chunk")
        return
    except RETRYABLE as e:
        if target.kind == "ollama":
            registry.mark_failed(target.node_key)
        if started:
            raise                  # COMMITTED: cannot fall back now
        # else: no chunk emitted yet → fall through to next candidate
```

The contract is precisely three rules:

1. A target may be skipped **only if it fails before the first chunk**.
2. Once `started` is true and a chunk has been yielded, a failure is fatal
   and re-raised — never a silent mid-stream switch.
3. Cloud targets use the same streaming path (`cloud_stream`) as Ollama:
   OpenAI-compatible and Anthropic SSE are translated chunk by chunk. A cloud
   target that fails before its first chunk — connection, non-2xx status, or an
   empty stream — is still skipped.

This gives **failover before first byte, stability after first byte**.

---

## 6. Telemetry flow — no hub

There is no Prometheus/collector/manager to scrape. Every node is both a
producer and a consumer.

- **Producer:** each node-agent exposes `:9888/metrics` (versioned JSON,
  e.g. `/metrics?version=1`) and `/health`. A node **announces** itself from its
  gateway's maintenance loop (`POST /v1/announce`), not from the agent.
- **Consumer:** a *routing* node pulls those endpoints lazily — at probe time,
  before it promotes a peer to a candidate. It does not maintain a long-lived
  collection pipeline to every peer.

Consequences:

- **Pull, not push-aggregate.** The metrics a router uses are fetched on
  demand, so the data is seconds-fresh at decision time and there is no
  central time-series to scale.
- **Fault isolation.** If one node's agent dies, only that node's telemetry
  goes dark; every other node keeps routing normally. No sink failure can
  halt the mesh.
- **The peer table is the shared state, and it is replicated by gossip, not
  coordinated.** Each node owns its own copy and re-derives decisions from
  it. There is no read-from-master.

```
      (no central collector; each arrow is a lazy pull or a self-report)
   A:9888/metrics ◄────────────┐ (pull at probe time)
      ▲                       ├──► B:4000 (router)
      └──► B:9888/metrics ◄────┘
```

---

## 7. Security posture

Security is mandatory and non-negotiable.

- **API key** is required for any bind that is not loopback. The default bind
  is `127.0.0.1`; if `gateway.bind_host` is changed to a non-loopback
  interface, a `gateway.api_key` must be present or the gateway refuses to
  start. The client supplies it as a Bearer token on `/v1/*`.
- **Cluster key** authenticates the peer-control surface. `peer.cluster_key`
  and each entry in `peers[].cluster_key` must agree; `/v1/announce` and
  `/v1/peers` verify it. A node with a mismatched or missing cluster key is
  not trusted for gossip.
- **Cloud keys come from the environment only.** `provider.api_key_env`
  names an environment variable (e.g. `ANTHROPIC_API_KEY`,
  `DEEPSEEK_API_KEY`, `KIMI_API_KEY`). No provider key may appear in the
  YAML config. The bundle refuses to read cloud credentials from disk.
- **Never commit secrets.** All configuration ships as
  the shipped config templates (`config.example.yaml`, `config.single-node.yaml`);
  real keys live in the environment.

---

## 8. Worked example — a `REASONING` task planned across peers

Three peer nodes in the cluster. Addresses are documentation-range
illustrations.

| Node | Serves | GPU state | Notes |
|------|--------|-----------|-------|
| A | small, mid, + reasoning model | idle | the reasoning node |
| B | small, mid | **busy** (high util) | would rather not take load |
| C | small, mid | idle | the backup |

Config sketch (valid against the stated schema):

```yaml
gateway:
  bind_host: 198.51.100.1     # must be the address peers dial (A's own), not 127.0.0.1
  port: 4000
  api_key: "<node-a-api-key>"  # required because bind_host is not loopback; falls back to AIFABRIC_API_KEY env
  cors_origins: ["*"]         # default is wildcard; restrict to your clients' origins
self:
  node_id: ""                 # blank -> UUID auto-generated + persisted to .aifabric-state.json
  name: node-a
  address: 198.51.100.1       # host other nodes reach THIS node on
  gateway_port: 4000
  ollama_port: 11434
  metrics_port: 9888
  cluster_key: "<CLUSTER_SHARED_SECRET>"
  models:
    default: qwen3.5:9b
    simple:  qwen3.5:4b
    reasoning: deepseek-r1:14b
peers:
  - { node_id: <a>, name: node-b, address: 198.51.100.2, gateway_port: 4000, ollama_port: 11434, metrics_port: 9888 }
  - { node_id: <b>, name: node-c, address: 198.51.100.3, gateway_port: 4000, ollama_port: 11434, metrics_port: 9888 }
discovery:
  mode: gossip
  announce_interval_s: 30
  peer_ttl_s: 300
  max_peers: 32
  broadcast_to: []
routing:
  classify_with_model: false
  max_attempts: 3
  max_hops: 2
  timeout_s: 30
classify:
  locale: "zh"
  keyword_file: ""
```

### Step 1 — classify

A client calls node A's gateway:

```
POST /v1/chat/completions
{ "model": "auto",
  "messages": [{"role":"user","content":"证明这个动态规划的正确性, 并给出复杂度分析"}],
  "stream": true }
```

Because `classify_with_model` is off and the prompt contains dynamic-planning /
proof / complexity keywords, the local classifier returns `REASONING`. (The
client could instead set `"task": "reasoning"` to force it.)

### Step 2 — build the ordered candidate list (all on node A)

- **Self (A):** has a reasoning model; local GPU is *idle* → not de-ranked.
  Ranked first.
- **Peer B:** has only small/mid; and its metrics show **high utilization** →
  punished by the capacity term; also lacks a reasoning model.
- **Peer C:** has only small/mid; GPU idle but no reasoning model → soft match
  only.

Ordered list on A: `[A(reasoning), C(mid), B(mid), cloud(...)]` —
capped at `max_attempts = 3`, so cloud is tried only if all three peers fail.

### Step 3 — dispatch with commit-on-first-chunk

`run_stream` begins on target A (self). Ollama opens the stream and, with the
first `data:` chunk emitted, `started` becomes **true** — node A is now
committed. The completion streams back to the client. For security, responses
carry **no topology markers** — the `node`/`backend`/`system_fingerprint` fields
that would reveal which physical node served the request are deliberately
omitted (see security.md).

### Step 4 — the failover branch (what would happen differently)

Suppose instead that A's own reasoning model had failed to load and *had*
returned `httpx.HTTPError` before any chunk. Then:

1. `registry.mark_failed("a")` records A as down and quarantines it for the
   fixed backoff window.
2. Because `started` is still false, the loop **falls through** to the next
   candidate, C.
3. C's `:9888/health` is probed; it is healthy; its `:9888/metrics` snapshot
   (idle, no reasoning model) is noted; the stream is opened on C. C becomes
   the committed target and the client gets a valid stream from C.

If C also failed, the loop would try B, and finally cloud. If B's local GPU
is busy, that is B's *decision* — when the request lands on B, B re-routes per
its own policy, honoring `max_hops = 2` so the forwarded request does not
loop.

### Result

```
client ──(1) classify REASONING──► A
                                   │ (2) order targets: [A, C, B, cloud]
                                   │ (3) try A ──first chunk──► COMMIT
                                   │      (A serves it locally)
                                   ▼
                              chunks stream to client
```

---

## 9. How this differs from a hub-and-spoke router

| Capability | Hub-and-spoke router | aifabric (decentralized) |
|------------|----------------------|-------------------------|
| **Control plane** | A central coordinator instructs spokes | No coordinator; every node decides for itself |
| **Peer registry** | Central DB / manager is the only source of truth | Gossip + TTL + seeds; each node owns a cache |
| **Telemetry** | Spokes push to a centralized collector; the hub is exposed if it dies | Each node-agent exposes metrics; routers **pull** lazily. No hub to fail |
| **Routing decision** | Central scheduler assigns work | Each node classifies + orders its own target list locally |
| **Failure of the hub** | Cluster degrades: all routing stops | Only that node stops; all other peers keep routing, and its load is re-absorbed |
| **Entry points** | Everything flows through the hub | Any peer is a valid entry point; all peers are symmetric |
| **Scale building** | Size the hub, then add spokes | Add peers; the mesh grows by gossip, no central capacity to grow |
| **State of peer info** | Authoritative, but centralized and single-sourced | Eventually consistent by gossip, but resilient and local |

The hub-and-spoke router optimizes for single-pane-of-glass control at the
cost of a single point of failure and a central hot spot. aifabric optimizes
for **autonomy and survivability**: any node can be the entry point, every
node can carry the request, and the cluster's knowledge is replicated by
gossip rather than coordinated.

---

## 10. Module map

The Python package (`aifabric/`) organizes the responsibilities above:

| Module | Responsibility |
|--------|----------------|
| `config` | Load + validate YAML (`gateway`, `self`, `peers[]`, `discovery`, `cloud`, `routing`, `classify`); enforce the loopback/api-key/cluster-key security rules |
| `peers` | The peer registry: self + seeds + gossip upserts + TTL eviction, plus liveness (`is_available`) and `mark_failed` backoff state |
| `routing` | Build the ordered target list (classify → capacity order → caps) |
| `backends` | `Target` model and transports: `ollama_stream` / `ollama_typed` / `cloud_stream` / `cloud_chat` |
| `classify` | Prompt → `TaskType` heuristics (optional model pass) |
| `errors` | `BackendError`, `NoBackendAvailable`, and the retryable-vs-bug distinction |
| `schemas` | OpenAI-compatible request models + `task` / `prefer` overrides |
| `fallback` | Target-list executor: `run_chat` fallback + `run_stream` commit-on-first-chunk |
| `gpu` | Local GPU busy sampling with hysteresis; de-ranks self only |
| `app` | The ASGI gateway: `/v1/*`, `/health`, `/status`, `/v1/peers`, `/v1/announce` |
| `cli` | `aifabric serve` / `agent` / `peers` / `models` |

The per-node telemetry daemon lives in `aifabric/agent.py` (`create_agent_app`)
and exposes the `:9888` surface (`/metrics`, `/health`). The router app on
`:4000` exposes the OpenAI API plus the peer-exchange surface (`/v1/announce`,
`/v1/peers`), and its maintenance loop is what pushes this node's self-report.

---

## 11. Design invariants

These properties must hold for the architecture to be correct:

1. **Symmetry.** No node has a role the others lack. Anyone can serve or route.
2. **Local decision.** Routing never requires a synchronous question to a
   remote authority; the target list is computable from the local peer table.
3. **No central state.** The peer table is replicated by gossip + TTL, never
   coordinated. A node is self-sufficient with only its own config.
4. **Commit once started.** A streaming response, once its first chunk is
   delivered, is never retargeted.
5. **Security before convenience.** Non-loopback bind requires an API key;
   cluster key authenticates the peer surface; cloud credentials are
   environment-only.
6. **Transient-transport vs failure distinguishability.** Retryable transport
   errors fall through to the next target; translation/logic bugs surface
   loudly rather than being silently masked as "node down".
7. **Self-local bias with safety.** A node keeps load local unless its own GPU
   is genuinely busy, and never offloads on a sampling failure.
8. **Bounded growth.** Gossip is capped (`max_peers`, `broadcast_to`), hops are
   capped (`max_hops`), attempts are capped (`max_attempts`), and stale peers
   are evicted by `peer_ttl_s`.
