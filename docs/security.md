# llmmesh Security Model

llmmesh is a decentralized peer-to-peer AI cluster router. Every node is a
**symmetric peer**: it runs local inference (Ollama), advertises its own GPU
state, routes requests to itself or any available peer, fails over among peers
then to cloud. Because a peer may be reachable, or actually bind, on a
non-loopback interface, and because it forwards provider credentials and model
payloads between hosts, security is not optional.

This document is the canonical security contract. It describes the defaults
shipped in `examples/config.example.yaml`, the invariants enforced by the
runtime (`llmmesh serve` and `llmmesh agent`), and the guarantees the code owes
to operators. Where this document and an implementation disagree, the tighter
behavior wins.

The binding default for both the gateway and the node-agent is `127.0.0.1`.
Any deviation from a loopback bind that is not accompanied by the required
credentials is treated as a configuration error and the node refuses to start.

---

## 1. Access Control

### 1.1 Gateway `api_key` is mandatory for any non-loopback bind

The gateway holds the external OpenAI-compatible surface
(`:4000/v1/chat/completions`, `/v1/completions`, `/v1/models`). It parses a
bearer token from each request.

- The accepted key comes from `gateway.api_key` in config.
- Requests are authenticated with `Authorization: Bearer <api_key>`.
- If `gateway.bind_host` is `127.0.0.1` (or another loopback / `::1`), an
  unset `api_key` is tolerated for local development.
- If `gateway.bind_host` is anything else (`0.0.0.0`, a LAN address, a
  tailnet/overlay address, etc.) **an unset or empty `api_key` is a fatal
  startup error.** The gateway will not bind.

Request flow:

1. A missing or unparseable `Authorization` header yields `401`.
2. A present but incorrect key yields `401` (indistinguishable from a missing
   key so that key-enumeration is not possible).
3. Any unauthenticated request is rejected before the body is read or routed.

> **Rule of thumb:** if a request did not present the correct bearer token, it
> never reaches a backend, a peer, or the classifier. Nothing about the cluster
> topology is revealed to an unauthenticated caller.

### 1.2 `cluster_key` authenticates the peer-federation surface

The federation endpoints `/v1/peers` and `/v1/announce` live **on the gateway**
(`:4000`) and are intra-cluster control-plane traffic. A single shared secret,
`cluster_key`, proves membership. (The node-agent on `:9888` serves only
`/metrics` and `/health`; its `/metrics` is also cluster-key-gated.)

- Every `peer` entry and the local `self` block carry a `cluster_key`.
- A node only accepts an `/v1/announce` or `/v1/peers` request if the presented
  `cluster_key` matches its local `cluster_key`.
- The `cluster_key` is sent in a custom request header (for example
  `X-Cluster-Key`) and is **never** placed in a URL query string, so it does not
  leak through proxy logs, browser history, or access logs.
- Because `cluster_key` is a shared symmetric secret across all peers, it must
  be strong and unique per cluster, and rotated when membership changes.

The cluster key protects only the control plane between peers. It does **not**
stand in for the gateway `api_key`, which protects the external model surface.
The two serve different trust boundaries and both must be set for multi-host
deployments.

### 1.3 The node-agent `/metrics` is authenticated

The node-agent (`:9888`) exposes a versioned metrics endpoint (`/metrics`) and
`/health`.

- `/metrics` is **not anonymous**. It is the agent's read-only telemetry and
  GPU/health snapshot. It is protected by `cluster_key` (and, when bound
  non-loopback, additionally by the peer's `metrics_port` being reachable only
  to trusted cluster members).
- `/health` is intentionally unauthenticated and minimal (liveness only). It
  leaks nothing about models, load, or topology.

The node-agent has **no** `/v1/announce` or `/v1/peers` endpoints — those peer
-federation routes are served by the gateway (§1.2).

> Design intent: `/metrics` describes the node's GPU, models, and request
> counters — useful to an attacker mapping the cluster. Gate it. `/health`
> exists so a load balancer or orchestrator can tell if the process is up
> without disclosing anything.

---

## 2. Proxy and Environment Boundaries

### 2.1 `trust_env=False` on ALL backends

Every outbound HTTP client in llmmesh — the Ollama backend client, every cloud
provider client (Anthropic, DeepSeek, Kimi, and any `cloud.providers.*` entry),
and every peer-federation client — is constructed with **proxy/trust
environment variables disabled** (`trust_env=False` in the client session /
`no_proxy` semantics).

Why this is mandatory:

- LLM/API SDKs honor `HTTP_PROXY`, `HTTPS_PROXY`, `http_proxy`, `https_proxy`,
  `ALL_PROXY`, and `NO_PROXY` from the process environment by default.
- On many hosts a system-wide transparent/forward proxy is installed and set
  to intercept `httpx`/`requests`/`requests-*` traffic, rewriting or replaying
  requests on the path to a provider.
- Provider credentials (`ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY`,
  `KIMI_API_KEY`) are attached as `Authorization` headers. A forward proxy that
  strips, caches, or logs those headers is a credential leak and a
  man-in-the-middle (MITM) trust boundary violation.

Therefore **all** backend clients must be created with `trust_env=False`. This
guarantees the provider keys go directly from the node to the upstream
authoritative endpoint, never through a process-level proxy.

- It applies equally to the **cloud** backends and to the **peer-federation**
  clients. A peer is just another upstream; `cluster_key` authority headers must
  also not traverse an unvetted proxy.
- There is currently **no** per-provider `proxy` config field — a provider can
  be reached directly only. If an operator needs a proxy, they must provide it
  at a lower layer (e.g. a transparent gateway in front of the node) rather than
  relying on the ambient `HTTP_PROXY`/`HTTPS_PROXY` environment, which llmmesh
  deliberately ignores.

> **Checklist:** grep the transport construction. If any `httpx`/
> `OpenAI`/SDK client is constructed without `trust_env=False` (or an
> equivalent `urllib3` `ProxyManager` purge of environment proxies), that is a
> HIGH severity finding.

### 2.2 Provider keys only from the environment

`cloud.providers.<name>` exposes `api_key_env` (not an inline `api_key`). A
provider's secret is read at request time from the named environment variable.

- `api_key_env: ANTHROPIC_API_KEY` reads `os.environ["ANTHROPIC_API_KEY"]`.
- **Only** `ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY`, `KIMI_API_KEY` are
  recognized provider key environments in the shipped examples, but the code
  accepts any name a config author specifies.
- An unset key environment for an enabled cloud provider is a configuration
  error; it fails loudly, never silently routing to a degraded path with a
  missing credential.
- Secrets are never written to config, never logged, never echoed in a
  `/status` or metrics response, and never placed in the URL.

### 2.3 `.env` is never committed

Secrets for development (provider API keys, `api_key`, `cluster_key`) are read
from the environment or from a `.env` loaded at runtime, but `.env` is in
`.gitignore`.

- No secret value, `.env` file, or `.env.example` containing a real secret is
  committed.
- `examples/config.example.yaml` must ship with placeholder / empty credential
  values only. `api_key: ""` and `cluster_key: ""` are acceptable in the
  example; real values are the operator's job.
- The repository must carry a `.gitignore` that excludes `.env`, `.env.*`,
  `*.pem`, `*.key`, and any local override of `config.example.yaml`.

---

## 3. Information Disclosure / Topology Leak

A key property of llmmesh is that a caller outside the cluster must not be able
to reconstruct the cluster topology, the hostnames, the hardware, or the
backing model from a single API response. The external renderer is
OpenAI-compatible and must stay that way.

### 3.1 No `system_fingerprint:gateway:*`

Response fields that echo internal identifiers must be sanitized. In
particular, any system fingerprint or provenance field must never begin with or
contain the literal `gateway:` prefix or a value that discloses a gateway
hostname/id. When a topology-agnostic fingerprint is required, use an opaque,
non-identifying token (e.g. a short random nonce or a stable `llmmesh` version
string), never a node id or hostname.

### 3.2 No `node:` / `backend:` fields

The external response shape may not expose which cluster node served a request,
nor which backend (local Ollama vs. a specific `cloud.providers.*` entry)
answered it. This means:

- No `node:` field, no `backend:` field, and no equivalent in the JSON body.
- No model name string that encodes the serving node (e.g. a provider-prefixed
  model id that would reveal the cloud path and ordering).
- Metrics (`/status`, the gateway's metrics) are the *control-plane*
  equivalent and may carry internal detail — but the **model** response surface
  (`/v1/chat/completions`, `/v1/completions`) must not.

### 3.3 Bounded upstream echo

Valid upstream responses are passed through as-is to preserve
OpenAI-compatibility, but echo of upstream *internal* metadata is bounded:

- Unknown / opaque fields from the upstream are not blindly echoed unless they
  are part of the documented OpenAI response schema.
- Nothing from an error path is echoed verbatim in a way that discloses the
  upstream host, provider SDK internals, or the node that produced it.

### 3.4 Health and status summaries never leak

`/health` is liveness-only. `/status` and `/v1/peers` on the gateway are
protected by `cluster_key` and are only reachable inside the trust boundary.

---

## 4. Abuse, Capacity, and Resource Limits

### 4.1 Request size cap

The request body size is bounded **at the gateway intake** (`:4000`).

- An inbound request exceeding the configured byte limit is rejected with
  `413 Payload Too Large` before any routing or upstream call.
- The cap applies to the raw request body (and to any base64-encoded media in
  vision/multimodal payloads), preventing a single caller from exhausting
  memory on the gateway or on a downstream peer.
- The node-agent (`:9888`) is a small telemetry endpoint and does not apply this
  cap; it accepts only `/metrics` and `/health` GETs.

### 4.2 Request rate limiting

The gateway rate-limits **per direct client host** to prevent one consumer from
starving peers and to blunt credential-stuffing and resource exhaustion.

- The limit is enforced on the authenticated model endpoints.
- `X-Forwarded-For` is deliberately **not** trusted (a client can forge it), so
  behind a reverse proxy every client shares one bucket — put a per-client
  limiter in front if you need per-user quotas.
- A throttled request surfaces as `429 Too Many Requests` (no `Retry-After`
  header is emitted by the built-in limiter).
- Rate limiting is distinct from failover: a throttled request is not a failed
  request, so it must not trigger peer failover.

### 4.3 No unbounded fan-out

`routing.max_attempts` and `routing.max_hops` bound how many tries and how many
hop-by-hop peer relays a single request may traverse. This prevents an
adversarially crafted or runaway request from infinitely traversing the peer
graph. `discovery.max_peers` bounds how many peers a node tracks, and
`discovery.peer_ttl_s` bounds how long a stale peer record survives, so the
cluster table cannot grow without limit.

---

## 5. Transport Security

### 5.1 Default bind and the loopback guard

- Default bind for both gateway (`gateway.bind_host`, default `127.0.0.1`) and
  agent (`self.address`/`self.metrics_port`, bound loopback by default) is
  loopback. The loopback path is trusted localhost only.
- Deviating from loopback requires credentials (§1.1). There is no silent
  "insecure mode": the process exits with a clear error.

### 5.2 mTLS / overlay-encryption note

By default the gateway and agent speak **plaintext HTTP** over whatever network
bound them. This is acceptable for the loopback default and for a trusted
private overlay network, but **it is not encrypted end-to-end**.

For deployments where peers communicate over anything other than a
trust-authenticated overlay:

- Terminate TLS (mTLS) at or in front of the gateway and agent endpoints so
  that `api_key` and `cluster_key` headers are not sent in cleartext on a
  shared network.
- On an overlay network, prefer the overlay's own identity + encryption (e.g. a
  WireGuard-style mesh with per-node keys) and restrict membership so only
  known peers can reach `:4000` and `:9888`.
- If the environment does not provide an authenticated, encrypted transport,
  treat any non-loopback bind as untrusted and back it with mTLS.

> **Operational guidance:** llmmesh trusts the transport layer for
> confidentiality. It does not roll its own channel encryption. Protect the
> cluster with mTLS or a private overlay; do not assume HTTP shields the
> `cluster_key` or provider keys on an open network.

---

## 6. Secret Inventory and Rotation

| Secret | Where stored | Where used | Rotate when |
|--------|--------------|------------|-------------|
| `gateway.api_key` | config / env | External model surface (`/v1/*`) | Compromise, membership change |
| `cluster_key` | config / env | Peer control plane (announce, peers, agent metrics) | Any member change, compromise |
| Provider keys | environment only (`api_key_env`) | Cloud `cloud.providers.*` | Provider-side revocation, leak |

- Never commit any of the above.
- `api_key_env` names are substituted at request time; there is no runtime
  path that materializes a provider key into the config or logs.
- On any suspected exposure, rotate the affected secret and roll it out to all
  peers before removing the old value (cooldown-aware, to avoid a split
  cluster).

---

## 7. Threat Model and Not-Covered

**llmmesh protects against:** unauthenticated access to the model surface;
unauthorized peers joining the cluster; leak of the cluster topology to external
callers; ambient proxy or MITM interception of provider credentials; unbounded
resource consumption; and disclosure of internal host/hardware identifiers.

**llmmesh does not itself provide:** end-to-end encryption of payload content
(see §5.2), web-application firewall / prompt-injection filtering on model
output, or per-user authorization granularity beyond a single shared gateway
`api_key`. Those are the operator's responsibility at the deployment boundary.

---

## 8. Security Checklist for Operators

- [ ] `api_key` set and strong; non-loopback bind fails without it.
- [ ] `cluster_key` set, strong, unique to the cluster, and same across peers.
- [ ] Node-agent `:9888` reachable only to trusted peers; `/metrics` gated.
- [ ] All backends constructed with `trust_env=False`; no unvetted proxy.
- [ ] Cloud provider keys provided via `api_key_env` (env), never in config.
- [ ] `.env` and `*.pem`/`*.key` are gitignored; not committed.
- [ ] Responses contain no `gateway:` fingerprint, no `node:`/`backend:` field.
- [ ] Request size cap and rate limiting configured for the gateway.
- [ ] Transport: loopback only, or mTLS / authenticated overlay on non-loopback.
- [ ] `routing.max_attempts`/`max_hops` and `discovery.max_peers` bounded.
