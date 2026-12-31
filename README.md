# AIFabric

**A peer-to-peer router for local model workloads.**

> **Language:** [English](README.md) · [简体中文](README.zh-CN.md) · [繁體中文](README.zh-TW.md) · [日本語](README.ja.md)

AIFabric connects machines that run local inference behind one OpenAI-compatible
endpoint. There is no central coordinator: each machine is a peer, reports its
own capacity, and takes a turn handling requests. When a peer is busy or offline,
the router tries the next one and only then considers a configured cloud fallback.

Point any OpenAI-compatible client at one node. The router forwards requests
to that node or any available peer, so the client can reach the compute of the
whole fabric without code changes.

![Request lifecycle with bounded admission](docs/images/admission-flow.svg)

*Admission is checked after routing and before backend dispatch. Limits apply per gateway process; the gateway does not reserve capacity on peers.*

Queued chats refresh the route when a slot opens. A disconnect during the
wait removes the request from the queue. During inference the gateway
cancels its upstream call. Ollama chat returns `finish_reason="length"`
when generation hits the token limit, including SSE. See the
[loopback and local model tests](docs/socket-integration.md).

## What it is, and what it isn't

- **Modality-agnostic fabric.** The peer-discovery, routing, and failover layers
  don't care what a payload is — they move *compute* around. The **first (and, as
  of `0.2.0`, only) implemented payload is text LLM inference** via Ollama and
  OpenAI-compatible cloud providers. Image, embedding, and speech backends are
  not implemented yet; adding them is future work.
- **Not an inference engine.** AIFabric doesn't serve models itself; it routes to
  the Ollama and cloud backends sitting behind each node.
- **Not a hub.** There is no controller. Every node is a peer.

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)
[![CI](https://github.com/dreamnight16/aifabric/actions/workflows/ci.yml/badge.svg)](https://github.com/dreamnight16/aifabric/actions/workflows/ci.yml)

---

## Why

- **Use the hardware you already have.** Idle GPUs become another route in the
  same private cluster.
- **OpenAI-compatible.** Works with the SDKs, libraries, and tools you already
  use. Drop `aifabric` into an existing `base_url` slot.
- **Local-first & private.** Your prompts stay on your own hardware until you
  explicitly delegate to a peer or to the cloud.
- **Resilient.** A request can move to a healthy peer when one node is busy or
  unavailable; cloud fallback is explicit and bounded.

---

## Quickstart

Requires Python 3.10+ and a local [Ollama](https://ollama.com) instance on each
node that will serve inference (the text-LLM payload).

```bash
# 1. Install the package (editable, from the repo root)
git clone https://github.com/dreamnight16/aifabric.git
cd aifabric
pip install -e .

# 2. Create your node config
#    single node, loopback-only, no auth needed:
cp examples/config.single-node.yaml config.yaml
#    (or copy the full two-node template and fill it in:)
# cp examples/config.example.yaml config.yaml
# For a single node the config just works as-is. For a mesh, set
# `gateway.bind_host` to this node's reachable address, a non-empty
# `gateway.api_key`, and `self.cluster_key` — see examples/config.example.yaml.

# 3. Start the gateway (the router / OpenAI endpoint) on this node
aifabric serve

# 4. On EVERY node that should join the mesh, run the agent (announce + metrics daemon)
aifabric agent
```

`aifabric serve` binds the OpenAI-compatible gateway on `127.0.0.1:4000` by
default. `aifabric agent` starts the per-node telemetry daemon on
`127.0.0.1:9888` (its `/metrics` is what peers probe for GPU/load). The
gateway's maintenance loop is what actually announces this node to its seed
peers, so running `aifabric serve` on a second machine is enough to make it a
discoverable peer (see [The peer model](#the-peer-model)).

### CLI reference

| Command | Purpose |
|---------|---------|
| `aifabric serve` | Run the router/gateway on this node |
| `aifabric agent` | Run the per-node announce/metrics daemon on this node |
| `aifabric peers` | List peers the gateway currently knows about |
| `aifabric models` | List models available across the mesh |

---

## The peer model

Every node is identical in role — there is no designated "hub". A node runs two
processes:

1. **The gateway** (`aifabric serve`, port `:4000`) — exposes the OpenAI API,
   classifies requests, builds a routing plan, dispatches to a target, and
   handles failover.
2. **The node agent** (`aifabric agent`, port `:9888`) — a per-node telemetry
   daemon that answers peer probes: its `/metrics` reports the node's GPU
   utilization/VRAM and the models it serves.

A request flows through the gateway like this:

1. **Classify** — the prompt is mapped to a task type (`simple`, `coding`,
   `code_debug`, `reasoning`, `agent`, or `general`) by deterministic
   keyword/scoring heuristics. A model-assisted classification pass
   (`routing.classify_with_model`) is declared but **not yet wired** — the
   classifier is always keyword-based (see
   [Current limitations](#current-limitations)).
2. **Pick a target pool** — the task type selects which nodes/models should
   handle it (e.g. a small local model for a trivial request, a reasoning model
   for a math proof).
3. **Dispatch** — the gateway calls itself or a peer over HTTP.
4. **Failover** — if a target is down or saturated, the request moves to the
   next candidate, then to a cloud provider in the configured `cloud.order`.

Two safety properties matter for streaming: a stream is only switched *before*
the first chunk is emitted. Once the gateway has sent the client its first
token, it is committed to that source — a client cannot rewind a partial SSE
stream, so mid-stream failover is deliberately avoided. Cloud providers stream
through the same path: OpenAI-compatible and Anthropic SSE are translated chunk
by chunk, not collapsed into one synthetic chunk.

---

## Single-node example

The simplest mesh is one node talking to its own local Ollama. This matches the
shipped `examples/config.single-node.yaml`:

```yaml
gateway:
  bind_host: 127.0.0.1
  port: 4000
  api_key: ""            # required for any non-loopback bind
  cors_origins: ["*"]    # default is wildcard; restrict to your clients' origins
  extra_system_prompt: ""

self:
  node_id: ""             # leave blank -> a UUID is generated and persisted once
  name: node-a
  address: 127.0.0.1      # host others reach this node on (use your Tailscale IP here)
  gateway_port: 4000
  ollama_port: 11434
  metrics_port: 9888
  cluster_key: change-me
  models:
    default: qwen3.5:9b
    simple:  qwen3.5:4b
    reasoning: deepseek-r1:14b

peers: []                 # single node: nothing to advertise yet

routing:
  classify_with_model: false
  max_attempts: 3
  max_hops: 4
  timeout_s: 30

classify:
  locale: en
  keyword_file: ""
```

Then talk to it exactly as you would to OpenAI:

```bash
aifabric serve
aifabric agent
```

```bash
curl http://127.0.0.1:4000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "auto",
    "messages": [{"role": "user", "content": "Explain what a mesh network is."}]
  }'
```

`model: "auto"` (the default) lets aifabric pick the model. Request with
`stream: true` to get an SSE stream of `chat.completion.chunk` objects,
identical in shape to OpenAI's.

---

## Two-peer example

Add a second machine that also runs Ollama, `aifabric serve`, and `aifabric agent`
— here it is `node-b` — and give each node a `peers` entry describing the other.
Node A's `config.yaml`:

```yaml
gateway:
  bind_host: <node-a-host>      # MUST be the address peers dial (e.g. Tailscale IP),
                                # not 127.0.0.1 — else cross-node routing can't work
  port: 4000
  api_key: <node-a-api-key>     # required because bind_host is not loopback
  cors_origins: ["*"]
  extra_system_prompt: ""

self:
  node_id: node-a
  name: node-a
  address: <node-a-host>        # how node-b reaches node-a (Tailscale/host)
  gateway_port: 4000
  ollama_port: 11434
  metrics_port: 9888
  cluster_key: shared-mesh-secret
  models:
    default: qwen3.5:9b
    reasoning: deepseek-r1:14b
  gpu:
    enabled: true
    util_high: 85
    util_low: 60
    free_vram_low_pct: 6
    free_vram_high_pct: 10

peers:
  - node_id: node-b
    name: node-b
    address: <node-b-host>      # hostname or IP reachable from node-a
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    cluster_key: shared-mesh-secret
    models:
      default: qwen3.5:9b
      simple: qwen3.5:4b

discovery:
  mode: gossip                  # static | gossip | both
  announce_interval_s: 30
  peer_ttl_s: 300
  max_peers: 32
  broadcast_to: []              # explicit "host:port" targets to announce to
```

Node B's `config.yaml` is symmetric, with `self.node_id: node-b` and a single
`peers` entry for `node-a`. With `discovery.mode: gossip`, each node periodically
pushes its self-report and accepts announces, so the mesh stays populated
without a controller. Any peer that fails its `peer_ttl_s` window is evicted.

A request for a model normally served by node-b will cross the wire to node-b:

```bash
curl http://node-a:4000/v1/chat/completions \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "Write a quicksort in Rust."}]}'
```

If node-b is down or its GPU is busy, the gateway falls back to the rest of the
plan — including cloud, if `cloud.enabled: true`.

---

## Endpoints

### Gateway (`aifabric serve`, default `:4000`)

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/v1/chat/completions` | OpenAI-compatible chat completions (streaming and non-streaming) |
| `POST` | `/v1/completions` | OpenAI-compatible legacy completions |
| `GET`  | `/v1/models` | Models available across the mesh (`api_key`-gated) |
| `GET`  | `/v1/metrics` | Request/error counters, admission snapshot, and a peer snapshot (`api_key`-gated) |
| `GET`  | `/health` | Gateway liveness probe (unauthenticated) |
| `GET`  | `/status` | Gateway, peer, and routing health overview (`cluster_key`-gated) |
| `GET`  | `/v1/peers` | Peers currently known to this gateway (`cluster_key`-gated) |
| `POST` | `/v1/announce` | Ingest a peer self-report (`cluster_key`-gated); returns `200 {"ok": true, ...}` |

### Node agent (`aifabric agent`, default `:9888`)

| Method | Path | Description |
|--------|------|-------------|
| `GET`  | `/metrics` | Per-node telemetry (GPU util/VRAM, models). `cluster_key`-gated unless bound to loopback with no key configured. |
| `GET`  | `/health` | Node agent liveness probe (unauthenticated, minimal) |

Errors are returned as OpenAI-style envelopes with standard status codes —
`401` for a bad/absent `api_key` or `cluster_key`, `429` when the rate limit is
hit, `413` for an oversized body, `502` for a backend failure, and `503` for
admission (`server_busy` when the queue is full, `queue_timeout` when a wait
expires) or when no target in the plan could complete the request.

---

## Non-standard fields

aifabric stays wire-compatible with OpenAI, and adds a few optional fields to
the request/response payloads.

**Request — `ChatCompletionRequest`:**

| Field | Type | Meaning |
|-------|------|---------|
| `task` | `string` | Override classification entirely. One of `simple`, `coding`, `code_debug`, `reasoning`, `agent`, `general`. Skips the heuristic classifier. |
| `prefer` | `string` | Explicitly target a node or model, e.g. a node id, `"primary"`, `"backup"`, a model-size tag like `"9b"`, or a specific model name. Bypasses routing heuristics. |

Response fields from reasoning backends also remain visible:

- `reasoning_content` — when the serving model emits a reasoning trace, it is
  carried on the returned `message` (and on the first `delta` of a stream) so
  clients can surface or discard it as they wish.

Both `task` and `prefer` are useful when an external router makes the decision
instead of the built-in heuristics; leave them unset to use the automatic
classifier and router.

---

## How to add a peer

There are two ways to bring a node into the mesh:

1. **Explicit `peers[]` entry.** Add a block to the node's `config.yaml`:

   ```yaml
   peers:
     - node_id: node-c
       address: <node-c-host>
       gateway_port: 4000
       ollama_port: 11434
       metrics_port: 9888
       role: primary            # optional
       cluster_key: shared-mesh-secret
   ```

   Then run `aifabric serve` and `aifabric agent` on the new node. The new node
   must use the same `cluster_key` so its announce/peers calls authenticate.

2. **Discovery.** Set `discovery.mode: gossip` (or `both`) so nodes announce
   themselves to the `peers[]` seeds (plus any `broadcast_to` `"host:port"`
   targets) every `announce_interval_s`, and each node tracks peers for
   `peer_ttl_s` before evicting them as stale. `static` mode uses only the
   `peers[]` seed list and sends no announce traffic.

Verify the mesh is populated with `aifabric peers` on any node.

---

## Configuration & security

- **`api_key`** is **required** in `gateway` for any `bind_host` other than
  `127.0.0.1`/`::1`. The default bind is loopback, where an empty key is fine.
- **`cluster_key`** in `peer` and in every `peers[]` entry authenticates the
  announce/peers interchange; mismatched keys are rejected.
- **Cloud credentials are never stored** in `config.yaml`. Each cloud provider
  reads its key from an environment variable named by `provider.api_key_env`
  (e.g. `ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY`, `KIMI_API_KEY`).
- Never commit `config.yaml` or any `.env`. The repo ignores both.
- **Rate limiting is off by default** and, when enabled
  (`routing.rate_per_minute`), is one bucket *per direct client host*. The
  router deliberately does **not** trust `X-Forwarded-For` — a header a client
  can forge — so behind a reverse proxy every client shares one bucket. Put a
  per-client limiter in front if you need per-user quotas.
- **Bounded admission is off by default**; set `routing.max_inflight` > 0 to cap
  concurrent backend dispatches in this gateway process. Up to
  `routing.max_waiters` requests wait FIFO for `routing.queue_timeout_s`; a full
  queue returns `503 server_busy`, and a timed-out wait returns
  `503 queue_timeout`. Streaming responses hold their slot until the stream ends,
  the client disconnects, or it is cancelled. This is **not a cluster-wide
  quota**: peer targets are contacted directly and this gateway reserves no
  capacity on them.
- Request bodies are capped at 8 MiB (`413` beyond that), enforced before any
  parsing.

The shipped templates are `examples/config.single-node.yaml` (loopback, no
auth — the quickest way to try it) and `examples/config.example.yaml` (the full
two-node, placeholder-credential template). Every setting is documented in
[`docs/config-reference.md`](docs/config-reference.md).

---

## Current limitations

aifabric is `0.2.0` and some config fields exist for forward-compatibility but
are **inert** — they are declared in the schema and defaulted, but not yet
honoured by the runtime. Enabling them has no effect. Where a doc describes one
as live, treat the code as authoritative. The canonical list lives in the
[`docs/config-reference.md`](docs/config-reference.md#not-yet-implemented-fields)
"Not-yet-implemented fields" table; in short:

- `discovery.probe_fallback` — declared; a peer's health is trusted from config
  (`assume_available_when_unknown`), no `/metrics` probe is sent.
- `routing.classify_with_model`, `routing.prefer_hint`, `routing.timeout_s` —
  declared, not read. The real outbound timeout is `backends.HTTP_TIMEOUT`.
- `classify.locale`, `classify.keyword_file` — declared, not read; the classifier
  ships built-in Chinese+English keyword lists.
- `gateway.max_request_tokens` — declared, not enforced.
- Unknown-model requests return `503` (no backend matched), not a `404`
  `ModelNotFound` — the typed error exists in `errors.py` but is never raised.

The admission cap is live but intentionally local: it is a per-process guard,
not a cluster-wide quota or a reservation on peers.

---

## Docs

Detailed guides live in [`docs/`](docs/):

- [`docs/config-reference.md`](docs/config-reference.md) — every config field, with defaults
- [`docs/architecture.md`](docs/architecture.md) — the design: symmetric peers, no hub
- [`docs/peer-discovery.md`](docs/peer-discovery.md) — how nodes find and forget each other
- [`docs/security.md`](docs/security.md) — the security contract and threat model
- [`docs/setup-generic.md`](docs/setup-generic.md) — cross-platform multi-node setup
- [`docs/socket-integration.md`](docs/socket-integration.md) — real-socket admission/SSE tests and what they do not prove

This README is the starting point.

## License

MIT — see [LICENSE](LICENSE).
