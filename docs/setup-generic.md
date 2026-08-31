# llmmesh — Cross-Platform Multi-Node Setup

llmmesh is a decentralized, OpenAI-compatible peer-to-peer AI cluster router. Every
node is a symmetric peer: it runs local inference (e.g. Ollama), advertises its own
GPU state via a `node-agent`, routes requests to itself or any available peer, fails
over among peers, then falls through to cloud.

This guide is generic and cross-platform. Replace every placeholder (IP addresses,
CIDR, keys, model names) with your own values.

---

## Prerequisites

- Python 3.10+ (recent stable recommended)
- `venv` and `pip` available
- A local inference backend per node (e.g. Ollama) is **optional** — a node can route
  to peers/cloud without serving inference locally. If you do run local inference,
  note the default port below.
- Network reachability between nodes over your overlay (see [Firewall](#14-firewall-illustrative-operator-editable))

---

## 1. Create a virtual environment

Always install into a venv so you never pollute the system interpreter.

```bash
python3 -m venv .venv
```

Activate it. On macOS/Linux:

```bash
source .venv/bin/activate
```

On Windows, use the venv activation script for your shell (it lives in the venv's
Windows `Scripts` directory). If you are using Git Bash on Windows, the POSIX form
above also works.

---

## 2. Install the package

```bash
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

- `-e` installs in editable (development) mode, so source changes take effect
  without reinstalling.
- `[dev]` pulls in the development/test extras.
- `python -m pip` is fully cross-platform — it never depends on which `pip` or
  `python` happens to be first on `PATH`.

Verify the CLI is available:

```bash
llmmesh --help
```

---

## 3. Create your config.yaml

The **only** shipped config is `examples/config.example.yaml`. Copy it to your
working config and edit it.

```bash
cp examples/config.example.yaml config.yaml
```

On Windows (PowerShell):

```powershell
Copy-Item examples/config.example.yaml config.yaml
```

At minimum, set:

- `gateway.bind_host` — to this node's reachable overlay address (not
  `127.0.0.1`) so the gateway *and* the node-agent are reachable by peers
- `gateway.api_key` — **required** whenever `gateway.bind_host` is not loopback
- `self.node_id` — a unique ID for this node
- `self.cluster_key` — shared secret authenticating announce/peers between nodes
- `self.address` — the same overlay address peers should dial (reaching both the
  gateway on `gateway_port` and the agent on `metrics_port`)

---

## 4. Gateway (this node)

The top-level `gateway` block controls the OpenAI-compatible router/gateway:

```yaml
gateway:
  bind_host: 127.0.0.1
  port: 4000
  api_key: "change-me-required-for-non-loopback"
  cors_origins: ["*"]
  extra_system_prompt: ""
```

> **Security:** if you bind to a non-loopback address (`0.0.0.0` or an overlay IP),
> `gateway.api_key` is **required**. On a pure loopback bind you may leave it empty.

---

## 5. This node's identity / advertise

```yaml
self:
  node_id: node-a
  name: node-a
  address: 10.10.0.10
  gateway_port: 4000
  ollama_port: 11434
  metrics_port: 9888
  cluster_key: "shared-secret"
```

`cluster_key` authenticates the announce and peers endpoints between nodes. Use the
**same value on every node** in the cluster unless a specific peer entry overrides it.

---

## 6. Peers

Add every other node under `peers`:

```yaml
peers:
  - node_id: node-b
    address: 10.10.0.11
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    role: peer
    cluster_key: "shared-secret"
  - node_id: node-c
    address: 10.10.0.12
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    role: peer
    cluster_key: "shared-secret"
```

- Each peer entry may override the global `self.cluster_key`.
- `role` is optional and describes a node's function (e.g. peer/coordinator/worker).

---

## 7. Discovery

```yaml
discovery:
  mode: gossip            # "static" (seed list only) | "gossip" (peer self-reports) | "both"
  announce_interval_s: 30
  peer_ttl_s: 300
  max_peers: 32
  broadcast_to: []        # extra "host:port" announce targets beyond the seeds
```

- `mode` — `static` uses only the config `peers[]` list (no announce traffic);
  `gossip` pushes self-reports to the seed `peers[]`/`broadcast_to` targets; `both`
  combines them.
- `announce_interval_s` — how often a node's gateway re-announces itself.
- `peer_ttl_s` — how long a peer stays valid without a fresh announce.
- `max_peers` — cap on tracked/relayed peers.
- `broadcast_to` — extra `"host:port"` destinations for announces (not a CIDR).

---

## 8. Routing

```yaml
routing:
  classify_with_model: true
  max_attempts: 3
  max_hops: 8
```

`max_attempts` limits retry/failover attempts; `max_hops` limits how many peer hops a
request may take; `classify_with_model` uses the node's own model to classify a request
instead of fast keyword rules.

---

## 9. Classification

```yaml
classify:
  locale: zh
  keyword_file: ""          # not yet wired; the classifier ships built-in zh+en keyword lists
```

The classifier uses built-in Chinese + English keyword heuristics. `locale` and
`keyword_file` are declared for forward-compatibility but are not yet read —
see [`config-reference.md`](config-reference.md#not-yet-implemented-fields).

---

## 10. Cloud fallback (optional)

```yaml
cloud:
  enabled: true
  # `order` lists provider NAMES (keys of `providers`), tried in order during
  # failover. Not tier labels like "local"/"peers".
  order:
    - anthropic
    - deepseek
  delegate: false
  providers:
    anthropic:
      name: anthropic
      kind: anthropic
      base_url: https://api.anthropic.com
      model: claude-example-model
      api_key_env: ANTHROPIC_API_KEY
    deepseek:
      name: deepseek
      kind: openai
      base_url: https://api.deepseek.com/v1
      model: deepseek-chat
      api_key_env: DEEPSEEK_API_KEY
```

Cloud API keys are read **only** from the environment variables named by
`api_key_env` (e.g. `ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY`, `KIMI_API_KEY`).
Never place a secret in `config.yaml`, and never commit one.

Export keys in your shell before starting the gateway:

```bash
export ANTHROPIC_API_KEY="..."
export DEEPSEEK_API_KEY="..."
export KIMI_API_KEY="..."
```

On Windows (PowerShell):

```powershell
$env:ANTHROPIC_API_KEY = "..."
$env:DEEPSEEK_API_KEY = "..."
```

---

## 11. Start the gateway

```bash
llmmesh serve
```

This runs the OpenAI-compatible router/gateway. Default binding is `127.0.0.1:4000`.

Verify:

```bash
curl http://127.0.0.1:4000/health
curl http://127.0.0.1:4000/status
curl http://127.0.0.1:4000/v1/models
curl http://127.0.0.1:4000/v1/peers
curl http://127.0.0.1:4000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $API_KEY" \
  -d '{"model":"example-model","messages":[{"role":"user","content":"hello"}]}'
```

Gateway endpoints:

- `POST /v1/chat/completions`
- `POST /v1/completions`
- `GET /v1/models`
- `GET /v1/metrics`
- `GET /health`, `GET /status`
- `GET /v1/peers`
- `POST /v1/announce` (peer self-report)

> Auth: the OpenAI-compatible surface (`/v1/models`, `/v1/metrics`,
> `/v1/chat/completions`, `/v1/completions`) takes `Authorization: Bearer
> <gateway.api_key>`. The peer-federation routes (`/v1/peers`, `/v1/announce`)
> take `X-Cluster-Key: <self.cluster_key>`.

---

## 12. Run the node-agent on each node

On each machine (in its own checkout, with its own `config.yaml` — unique
`self.node_id`, `self.address` set to that node's overlay IP):

```bash
llmmesh agent
```

The node-agent daemon exposes:

- `GET /health` — open liveness probe
- `GET /metrics` — per-node telemetry (GPU util/VRAM, models); `cluster_key`-gated

It has **no** `/v1/announce` or `/v1/peers` routes — those are gateway-side
(`:4000`) and are what peers push their self-report to.

Verify locally:

```bash
curl http://127.0.0.1:9888/health
curl http://127.0.0.1:9888/metrics
```

---

## 13. Inspect peers / models

```bash
llmmesh peers    # list known peers
llmmesh models   # list available/known models
```

---

## 14. Firewall (illustrative, operator-editable)

Only the ports needed for cross-node traffic should be reachable, and only from the
overlay CIDR. **The CIDR and hosts below are placeholders.** Replace them with your
actual overlay network, deployed ports, and addresses. The overlay CIDR for a cluster
is typically a private/unroutable range (e.g. a WireGuard, ZeroTier, Tailscale, or
VPN subnet) — adjust to yours.

Ports in use:

- Gateway: `4000`
- Node-agent: `9888`
- Ollama (local inference): `11434`

**Linux (ufw):**

```bash
sudo ufw allow from 10.10.0.0/16 to any port 4000 proto tcp
sudo ufw allow from 10.10.0.0/16 to any port 9888 proto tcp
sudo ufw allow from 10.10.0.0/16 to any port 11434 proto tcp
```

**Linux (nftables):**

```bash
sudo nft add rule inet filter input ip saddr 10.10.0.0/16 tcp dport 4000 accept
sudo nft add rule inet filter input ip saddr 10.10.0.0/16 tcp dport 9888 accept
sudo nft add rule inet filter input ip saddr 10.10.0.0/16 tcp dport 11434 accept
```

**macOS (pfctl)** — write a rule file and load it:

```
pass in proto tcp from 10.10.0.0/16 to any port 4000
pass in proto tcp from 10.10.0.0/16 to any port 9888
pass in proto tcp from 10.10.0.0/16 to any port 11434
```

```bash
sudo pfctl -f /etc/pf.conf -e
```

**Windows Firewall (PowerShell, as Administrator):**

```powershell
New-NetFirewallRule -DisplayName "llmmesh gateway" -Direction Inbound -Action Allow -Protocol TCP -LocalPort 4000 -RemoteAddress 10.10.0.0/16
New-NetFirewallRule -DisplayName "llmmesh agent"   -Direction Inbound -Action Allow -Protocol TCP -LocalPort 9888 -RemoteAddress 10.10.0.0/16
New-NetFirewallRule -DisplayName "llmmesh ollama"  -Direction Inbound -Action Allow -Protocol TCP -LocalPort 11434 -RemoteAddress 10.10.0.0/16
```

Keep loopback (`127.0.0.1`) open for local operations. Prefer binding the gateway to
the overlay IP rather than `0.0.0.0` so it is reachable from peers but not exposed to
the public internet. Binding to a non-loopback address requires `gateway.api_key`.

---

## Security reminders

- `gateway.api_key` is **required** for any non-loopback bind. Never leave it empty
  when exposing beyond loopback.
- `cluster_key` authenticates announce/peers. Keep it secret and shared only among
  your nodes.
- Cloud API keys come **only** from environment variables (`ANTHROPIC_API_KEY`,
  `DEEPSEEK_API_KEY`, `KIMI_API_KEY`, …). Never hardcode them in source or config.
- Never commit secrets. Keep `config.yaml` (and any `*.key`/`.env`) out of version
  control.
- The default gateway/agent binding is loopback (`127.0.0.1`). Change it deliberately.
- Scope firewall rules to the overlay CIDR only, not `0.0.0.0/0`.
