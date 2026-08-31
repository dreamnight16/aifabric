# AIFabric

**Version:** 0.1.0 | **Ports:** gateway `:4000`, node-agent `:9888` | **Stack:** Python 3.10+ / FastAPI / httpx / pydantic v2 / uvicorn / pyyaml

## What

A decentralized AI compute fabric with an OpenAI-compatible API. It is modality-agnostic by design; in `0.1.0` the implemented payload is text LLM inference. Every node is a symmetric peer: it serves local Ollama inference, advertises its own GPU state, routes each request to itself or any available peer, fails over among peers, then to a cloud provider. No central coordinator or control plane.

## Quick Start

```bash
./setup.sh                 # creates .venv, installs '.[dev]', runs pytest
source .venv/bin/activate
cp examples/config.example.yaml config.yaml   # then edit it
aifabric serve              # start the router (gateway) on :4000
aifabric agent              # start the per-node telemetry agent on :9888
python -m pytest           # run the test suite
ruff check .               # lint
```

## Commands

```bash
pip install -e '.[dev]'    # editable install with dev deps
aifabric serve              # gateway / router (default 127.0.0.1:4000)
aifabric agent              # node-agent telemetry daemon (default :9888)
aifabric peers              # print peers this node sees
aifabric models             # print models this node can route to
python -m pytest           # run tests (asyncio_mode=auto, testpaths=tests)
pip install pytest-cov && python -m pytest --cov=aifabric --cov-fail-under=80
ruff check .               # lint
```

## Architecture

```
aifabric/                   # the router/gateway package
  app.py      create_app()         FastAPI factory for the router peer (the gateway)
  agent.py    create_agent_app     FastAPI factory for the node-agent (telemetry)
  cli.py      main()               CLI entrypoint: serve / agent / peers / models
  config.py   Settings, load_settings  YAML config model + loading (env resolution)
  schemas.py                    OpenAI-compatible request models
  peers.py    PeerRegistry       peer discovery + health tracking by stable node_id
  routing.py  build_targets, finalize_plan  best-first plan + `prefer` + cloud fallback
  fallback.py run_chat, run_stream  chain-of-fallback executor (stream commit contract)
  backends.py build_targets_from_plan  Target adapters (Ollama / OpenAI / Anthropic)
  classify.py classify()         prompt -> TaskType (simple/coding/code_debug/reasoning/agent/general)
  gpu.py      LocalGpuMonitor    local nvidia-smi probe + hysteresis busy decision
examples/config.example.yaml   the only shipped config (copy to config.yaml)
tests/                         pytest suite (FastAPI TestClient + unit tests)
scripts/smoke_test.py          standalone smoke test against a running gateway
```

A request flows: `classify(prompt)` → `routing.finalize_plan()` → `build_targets()` → `fallback.run_chat()`/`run_stream()`, which dispatch through `backends.py` to a peer's Ollama or a cloud provider. `/v1/models` is assembled from the `PeerRegistry` but de-identifies peers (labelled `self`/`peer`).

## Key Files

- `aifabric/app.py` — gateway: auth, 8 MiB body limit, rate limit, `/v1/chat/completions` route + stream commit
- `aifabric/agent.py` — node-agent: `GET /health`, `GET /metrics` (cluster-key gated)
- `aifabric/peers.py` — `PeerRegistry`: `candidates()`, `snapshot()`, `merge_announce()`, `prune_expired()`
- `aifabric/routing.py` — `decide()`/`finalize_plan()`: capability→model mapping, `prefer` hints, cloud fallback
- `aifabric/fallback.py` — `run_chat`/`run_stream`: RETRYABLE-only fallback; never switches a started stream
- `aifabric/backends.py` — Ollama/OpenAI/Anthropic adapters; every httpx client `trust_env=False`
- `aifabric/config.py` — `Settings`+`load_settings()`; cloud keys via `resolve_api_key()` (env only)
- `aifabric/gpu.py` — `LocalGpuMonitor.is_busy()` + `decide()` hysteresis

## Configuration

YAML via `examples/config.example.yaml`; env vars `AIFABRIC_CONFIG`, `AIFABRIC_API_KEY`, `AIFABRIC_STATE`. See `.env.example`.

| Variable | Required | Description |
|----------|----------|-------------|
| `gateway.api_key` (or `AIFABRIC_API_KEY`) | off-loopback | Client bearer token for the OpenAI surface |
| `self.cluster_key` | off-loopback | Shared secret gating `/v1/announce`, `/v1/peers`, `/status`, `/metrics` |
| `gateway.bind_host` | — | Default `127.0.0.1`; non-loopback bind refuses to start without a key |
| `cloud.providers.*` | — | Provider creds via `api_key_env` env var only |

## Security Invariants

Never commit `config.yaml`/`.env` (both gitignored). Cloud keys resolve ONLY from `provider.api_key_env` env vars — an inline `api_key` is ignored. Non-loopback **gateway** bind requires `gateway.api_key` or `AIFABRIC_API_KEY`; non-loopback **agent** bind requires `cluster_key`. `cluster_key` gates `/v1/announce`, `/v1/peers`, `/status` (and agent `/metrics`). Request bodies are capped at 8 MiB (`413`). `X-Forwarded-For` is deliberately NOT trusted for rate limiting (it is forgeable; `request.client.host` is used). Peers' hostnames/real IPs are never exposed on `/v1/models` — de-identified as `self`/`peer`.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md). Deeper guides are in [docs/](docs/).
