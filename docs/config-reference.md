# Configuration reference

`aifabric` reads a YAML config (JSON also works) from an explicit `AIFABRIC_CONFIG`
path, or from `config.yaml` in the working directory, else falls back to built-in
defaults. Every field below maps to the Pydantic schema in
`aifabric/config.py` — the two never diverge (a field that exists here also
exists there, and vice-versa).

The only shipped templates are `examples/config.single-node.yaml` (loopback,
no auth — the quickest way to try it) and `examples/config.example.yaml`
(two-node, placeholder credential/address values).

## Gateway

| Field | Type | Default | Meaning |
|-------|------|---------|---------|
| `bind_host` | `str` | `127.0.0.1` | Address the OpenAI-compatible router listens on. Binding a non-loopback value **requires** a non-empty `gateway.api_key` (or `AIFABRIC_API_KEY` env), else the node refuses to boot. |
| `port` | `int` | `4000` | Port for the `/v1/*` router surface. |
| `api_key` | `str` | `""` | Secret clients present via `Authorization: Bearer`. Blank is fine for loopback; required off-loopback. |
| `api_key_env` | `str` | `AIFABRIC_API_KEY` | Env var consulted when `api_key` is blank (runtime fallback). |
| `cors_origins` | `list[str]` | `["*"]` | Allowed CORS origins. Accepts a comma string too (`"*"` or `"a,b"`). Default is wildcard — restrict this for a public deployment. |
| `extra_system_prompt` | `str` | `""` | Prefix appended to every system prompt that passes through this node. |
| `max_request_tokens` | `int?` | `null` | Reserved (not yet enforced). |

## Self (this node)

Where `self`-reachable service ports and capabilities are declared. See
`Peers` for the field table — `self` is just a `PeerConfig` with the same shape.

## Peers

Every entry under `peers[]` is a `PeerConfig`. `self` uses the same shape.

| Field | Type | Default | Meaning |
|-------|------|---------|---------|
| `node_id` | `str` | `""` | Stable UUID. Blank on `self` → one is generated and persisted to `.aifabric-state.json`. |
| `name` | `str` | `""` | Human label (hostname) shown in `/v1/peers` and used as a routing label. |
| `address` | `str` | `127.0.0.1` | Host/IP others use to reach this node (no scheme). For `self`, the overlay/public address you want peers to dial. |
| `gateway_port` | `int` | `4000` | This node's router (`:v1`) port. |
| `ollama_port` | `int` | `11434` | This node's local Ollama port. |
| `metrics_port` | `int` | `9888` | This node's telemetry-agent port. |
| `role` | `str?` | `null` | Soft hint, not authoritative. |
| `cluster_key` | `str` | `""` | Group secret that must match all peers; authenticates `/v1/announce` + `/v1/peers`. Blank disables gossip. |
| `assume_available_when_unknown` | `bool` | `true` | Treat a never-probed peer as reachable (health is trusted from config). |
| `kind` | `str` | `ollama` | How this peer runs inference. |
| `gpu` | `GPUThreshold` | see below | This peer's busy thresholds. |
| `models` | `Models` | see below | Routing capabilities → model name. |

### `models`

Routing capability → the model that serves that class. Empty capability means
"this peer cannot serve that class".

| Field | Default |
|-------|---------|
| `default` | `""` (general catch-all) |
| `general` | `""` |
| `simple` | `""` (fast/cheap) |
| `coding` | `""` (steady code work) |
| `reasoning` | `""` (heavy CoT/math) |
| `agent` | `""` (multi-step tool use) |

### `gpu` (`GPUThreshold`)

| Field | Default | Meaning |
|-------|---------|---------|
| `util_high` | `85` | Utilization % at/above → busy. |
| `util_low` | `60` | Below this (with VRAM clear) → not busy. |
| `free_vram_low_pct` | `6` | Free VRAM % at/below → busy. |
| `free_vram_high_pct` | `10` | Free VRAM % above (with util low) → clear. |
| `probe_interval_s` | `5` | Seconds between local GPU probes. |
| `enabled` | `true` | If false, the node never de-ranks itself for GPU reasons. |

The two trigger points form a hysteresis band so the busy flag doesn't flip at
the edge.

## Discovery

| Field | Type | Default | Meaning |
|-------|------|---------|---------|
| `mode` | `str` | `gossip` | `static` (seed list only, no announce traffic), `gossip` (self-reports to seeds + `broadcast_to`), or `both`. |
| `announce_interval_s` | `float` | `30` | How often this node advertises itself. |
| `peer_ttl_s` | `float` | `300` | How long a peer stays alive without a fresh announce. |
| `max_peers` | `int` | `32` | Bound on the in-memory peer registry. |
| `probe_fallback` | `bool` | `true` | *Declared; not yet wired to an HTTP probe* — see the "Not yet implemented" table. |
| `broadcast_to` | `list[str]` | `[]` | Extra `host:port` announce targets beyond the seed list. |

## Cloud

| Field | Type | Default | Meaning |
|-------|------|---------|---------|
| `enabled` | `bool` | `true` | Master switch for cloud fallback. |
| `order` | `list[str]` | `[]` | Provider **names** to try in order (matched against `providers` keys). |
| `delegate` | `bool` | `true` | Advertise this node's cloud to peers. |
| `max_hops` | `int` | `2` | Max delegation depth when forwarding through a peer. |
| `providers` | `dict` | `{}` | Named `CloudProvider` entries. |

### `providers.*` (`CloudProvider`)

| Field | Type | Default | Meaning |
|-------|------|---------|---------|
| `name` | `str` | — | Provider label (must match a key in `order`). |
| `base_url` | `str` | `""` | API base. The backends append the path themselves — do **not** add `/v1` to an Anthropic URL (it would double). |
| `api_key_env` | `str` | `""` | Env var holding the key. **Keys come from the environment only.** |
| `api_key` | `str` | `""` | **Ignored.** An inline key on disk is deliberately not honoured (a committed secret). |
| `model` | `str` | `""` | Default model this provider serves. |
| `kind` | `str` | `openai` | `openai` (OpenAI-compatible `/chat/completions`) or `anthropic` (Messages API). |
| `enabled` | `bool` | `true` | Toggle this provider. |

## Routing

| Field | Type | Default | Meaning |
|-------|------|---------|---------|
| `max_hops` | `int` | `2` | Max delegation depth. |
| `max_attempts` | `int` | `0` | Cap on plan targets tried per request (`0` = unlimited). |
| `classify_with_model` | `bool` | `false` | *Declared; not yet wired* — the classifier is always keyword-based. |
| `prefer_hint` | `str` | `auto` | *Declared; not yet read.* |
| `timeout_s` | `float` | `30` | *Declared; not yet read.* The real outbound timeout is `backends.HTTP_TIMEOUT` (connect 5s, read 600s). |
| `rate_per_minute` | `int` | `0` | Per-**client-host** request cap per minute (`0` = disabled). One bucket per direct host; `X-Forwarded-For` is intentionally not trusted. |
| `max_inflight` | `int` | `0` | Max concurrent backend dispatches held by this gateway process (`0` = disabled). |
| `max_waiters` | `int` | `0` | Max requests waiting FIFO for a slot (requires `max_inflight > 0`). |
| `queue_timeout_s` | `float` | `5` | Max seconds a waiter may wait (must be `> 0` when `max_waiters > 0`). |

## Classify

| Field | Type | Default | Meaning |
|-------|------|---------|---------|
| `locale` | `str` | `zh` | *Declared; not yet read.* The classifier ships built-in Chinese+English keyword lists. |
| `keyword_file` | `str?` | `null` | *Declared; not yet read.* External keyword overrides are not wired. |

## Not-yet-implemented fields

These exist in the schema for forward-compatibility but are inert as of
`0.1.0`. Enabling them has no effect. Where the docs describe them as live,
treat the code as authoritative.

| Field or behavior | Status |
|-------------------|--------|
| `discovery.probe_fallback` | Declared, never read — peer health is trusted from config (`assume_available_when_unknown`), no HTTP probe is sent. |
| `routing.classify_with_model` | Declared, never read — `classify.py` is pure keyword heuristics. |
| `routing.prefer_hint`, `routing.timeout_s` | Declared, never read. |
| `classify.locale`, `classify.keyword_file` | Declared, never read. |
| `gateway.max_request_tokens` | Declared, not enforced. |
| `models.agent`, *peer `proxy`* | No `proxy` field exists in the schema, and the `agent` model capability is routed like any other. |
