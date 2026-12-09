# Contributing to AIFabric

Thanks for contributing to **AIFabric** — a decentralized AI compute fabric that pools your scattered local GPUs into one OpenAI-compatible endpoint. It is modality-agnostic by design; the implemented payload today is text LLM inference. Every node is a symmetric peer: it runs local Ollama inference, advertises its own GPU state through a node-agent, routes requests to itself or any available peer, fails over among peers, then to cloud providers.

This guide covers environment setup, tooling, testing, how to extend the codebase (backends and classifier locales), and commit conventions.

---

## Project layout

```
aifabric/
├── aifabric/              # The router/gateway package
│   ├── config.py         # YAML config loading + validation
│   ├── peers.py          # Peer discovery + health tracking
│   ├── routing.py        # Peer selection + failover ordering
│   ├── backends.py       # Backend adapters (Ollama, cloud providers)
│   ├── classify.py       # Task-type classifier (built-in zh+en keyword heuristics)
│   ├── errors.py         # Typed error hierarchy for the HTTP API
│   ├── schemas.py        # Request/response models (OpenAI-compatible)
│   ├── fallback.py       # Chain-of-fallback orchestration
│   ├── gpu.py            # GPU state reading (local nvidia-smi probe + hysteresis)
│   ├── app.py            # FastAPI factory for the router peer (`create_app`)
│   ├── agent.py          # Per-node telemetry/metrics daemon (`create_agent_app`)
│   └── cli.py            # `aifabric` CLI entrypoint (`serve`/`agent`/`peers`/`models`)
├── examples/
│   ├── config.single-node.yaml  # loopback, no auth — quickest to try
│   └── config.example.yaml      # full two-node template (placeholders)
└── tests/
```

The two processes and their surface:

- **Gateway** (default bind `127.0.0.1:4000`), CLI: `aifabric serve`
  - Public endpoints:
    - `POST /v1/chat/completions`
    - `POST /v1/completions`
    - `GET  /v1/models`
    - `GET  /health`
    - `GET  /status`
    - `GET  /v1/peers`
    - `POST /v1/announce`
- **Node-agent** (default bind `127.0.0.1:9888`), CLI: `aifabric agent`
  - Public endpoints:
    - `GET  /metrics` (per-node telemetry; `cluster_key`-gated)
    - `GET  /health`
- **Read-only CLI**: `aifabric peers`, `aifabric models`

---

## Dev environment setup

### Prerequisites

- Python **3.10+**
- `uv` recommended (or `pip` + a virtualenv)
- A local **Ollama** install (needed for the peer/server role; not required to run just the gateway)

### Install

```bash
git clone <your-fork-url> aifabric
cd aifabric

# Create a virtual environment (uv)
uv venv && uv pip install -e ".[dev]"

# Or with plain pip
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
```

### Configure

aifabric reads one YAML config file. Copy a shipped template before running anything:

```bash
cp examples/config.example.yaml aifabric.yaml
```

The gateway **requires an `api_key` whenever it binds to a non-loopback address**. The default bind host is `127.0.0.1`, which is loopback and does **not** require a key — but for any non-loopback bind you must set `gateway.api_key` or startup will refuse to bind. Similarly, `cluster_key` authenticates `/v1/announce` and `/v1/peers`; set a strong value on any multi-node cluster.

Keep secrets out of git. Cloud provider keys are **only** read from environment variables, never from YAML:

- `ANTHROPIC_API_KEY`
- `DEEPSEEK_API_KEY`
- `KIMI_API_KEY`

Each cloud provider in `cloud.providers` names its credential via `api_key_env`. Never commit secrets to the repo.

### Run it

```bash
# Start the router/gateway
aifabric serve

# Start the per-node announce/metrics daemon
aifabric agent

# Inspect the mesh
aifabric peers
aifabric models
```

---

## Linting & formatting

aifabric uses **ruff** and **black** (plus **isort**). All are configured in
`pyproject.toml` and enforced in CI.

```bash
# Run the full stack across the repo
ruff check .
ruff format --check .
black --check aifabric tests
isort --check-only aifabric tests

# Apply everything
ruff check --fix .
ruff format .
black aifabric tests
isort aifabric tests
```

Recommended order: **isort → black → ruff**. All three are configured in
`pyproject.toml`.

---

## Running tests

The test suite runs on **pytest**.

```bash
# Run the whole suite
pytest

# With coverage (aim for >= 80%)
pytest --cov=aifabric --cov-fail-under=80

# A single module
pytest tests/test_routing.py

# A single test
pytest tests/test_routing.py::test_fails_over_to_cloud
```

Admission, SSE disconnect, and peer failover also have real-socket tests in
`tests/test_socket_integration.py`; two-gateway discovery is in
`tests/test_socket_gossip.py`. They start uvicorn on ephemeral ports and
use independent `httpx` clients instead of `TestClient`; see
[`docs/socket-integration.md`](docs/socket-integration.md) for the cases,
commands, and the boundary between the real gateway path and the fake upstream.

Follow the **AAA** (Arrange–Act–Assert) pattern and write tests first (TDD) for new behavior. Prefer the compact `assert` style with descriptive test names.

---

## How to add a provider / backend

Backends live in `aifabric/backends.py`. A backend turns a normalized request (from `aifabric/schemas.py`) into a completion from one concrete provider. Adding one is a four-step change:

### 1. Add a config entry

In `examples/config.example.yaml`, under `cloud.providers`, add a named provider. The schema is:

```yaml
cloud:
  enabled: true
  order: ["anthropic", "deepseek", "my-provider"]   # failover order
  delegate: false
  providers:
    my-provider:
      name: my-provider
      kind: openai          # one of the backend "kind" strings
      base_url: "https://api.example.com/v1"
      model: "example-large"
      api_key_env: MY_PROVIDER_API_KEY
```

`order` controls the sequence in which cloud providers are tried during failover. A
provider's key is read only from the environment variable named by `api_key_env` —
an inline `api_key` is deliberately ignored.

### 2. Register the backend adapter

In `aifabric/backends.py`, subclass or factor the provider logic so it:

- Takes `(model, messages, **params)` and returns a completion result.
- Raises a typed error from `aifabric/errors.py` (so routing/failover can distinguish a retryable outage from a hard request error).
- Does **not** take the API key as an argument — read it from the environment using the provider's `api_key_env` value. Never accept or log a key in the request path.

Register the new backend under the `kind` you declared in config (existing kinds typically include `ollama` for peers and the cloud `kind`s such as `openai`/`anthropic`-family). Map the config entry to the adapter in the backend lookup function.

### 3. Tests

Add `tests/test_backends.py` (or extend it) covering:

- Correct URL/payload construction from the config values.
- Correct handling of a missing `api_key_env` value (must fail fast).
- Correct mapping of provider errors into the typed `errors.py` hierarchy.

### 4. Wire failover (if it should participate in cloud fallback)

If the provider should be part of the peer→cloud failover chain, add it to `cloud.order` in the config and make sure `routing.py` / `fallback.py` can construct your backend from the config entry.

---

## How to add a classifier locale

> **Implementation status.** The shipped classifier (`aifabric/classify.py`)
> uses **built-in** Chinese + English keyword lists and does **not** read
> `classify.locale` or `classify.keyword_file` yet — those config fields exist in
> the schema but are inert. The steps below describe the *intended* pluggable
> locale mechanism, which is **not yet implemented**. Treat them as design
> intent; where they conflict with the code, the code wins.

`aifabric/classify.py` decides which locale/request-classification rules apply to an incoming request. The selection is driven by `classify.locale` and `classify.keyword_file` in the config.

```yaml
classify:
  locale: zh            # active locale
  keyword_file: locales/zh.json
```

### 1. Create the keyword file

Add a JSON file with the keyword lists for the new locale (e.g. `aifabric/locales/fr.json`):

```json
{
  "locale": "fr",
  "keywords": {
    "translate": ["traduction", "traduire", "traduis"],
    "summarize": ["résumé", "résumer", "resume ceci"],
    "code": ["code", "programme"]
  }
}
```

Rules live in a granular schema: a `locale` identifier and a map of task keys to trigger phrases.

### 2. Register the locale

`aifabric/classify.py` keeps a registry of locales. Add an entry mapping your locale id (`"fr"`) to the loader and the default keyword list. If the classifier reads the keyword file directly from config (`classify.keyword_file`), provide the path in the example config and to the classifier's default set.

### 3. Referenced from config

Update `examples/config.example.yaml` so the locale and its keyword file are wired together.

### 4. Tests

Add tests in `tests/test_classify.py`:

- A request containing a trigger phrase from the new locale resolves to the expected task.
- An empty/unknown language falls back to the default locale without raising.
- Missing keyword file fails fast with a clear error.

---

## Commit conventions

aifabric uses **Conventional Commits**. The prefix must be one of:

```
feat   A new feature
fix    A bug fix
refactor  A code change that neither fixes a bug nor adds a feature
docs   Documentation only
test   Tests only (add/modify/remove tests)
chore  Build/tooling/dependency changes
perf   A performance improvement
ci     CI configuration changes
```

Format:

```
<type>: <summary>

<optional body — why, not what>
```

Examples:

```
feat: add fallback to cloud providers after peer exhaustion
fix: require api_key on non-loopback bind
docs: document node-agent announce contract
```

Rules:

- Wrap the summary at 72 characters; imperative mood, no trailing period.
- Keep the first line to a single logical change. Split large changes into multiple focused commits.
- Reference a related issue/PR where helpful (`fix: ... (#123)`).
- Run the full lint, format, and test suite before pushing.

---

## Definition of done

Before opening a PR, verify all of the following:

- [ ] `ruff check .` clean
- [ ] `black --check` and `isort --check-only` clean
- [ ] Full `pytest` suite passes
- [ ] Coverage >= 80% for any new/changed code
- [ ] No secrets, keys, or machine-specific detail (hostnames, IPs, hardware names) in commits
- [ ] `examples/config.example.yaml` (and `config.single-node.yaml`) updated for any new config surface

## Security notes

- **api_key is mandatory** for any non-loopback gateway bind — never ship a key for a public bind.
- **cluster_key** authenticates `/v1/announce` and `/v1/peers`; treat it as a shared secret.
- Cloud provider keys come **only** from the environment (`ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY`, `KIMI_API_KEY`, or a provider's own `api_key_env`). Never in YAML, never in code, never in git history.
- The default `gateway.bind_host` is `127.0.0.1`. Keep non-loopback binds intentional and key-protected.
