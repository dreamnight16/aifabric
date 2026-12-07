# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/).

## [0.2.0] - 2026-12-07

### Added

- Bounded admission in each gateway process: `routing.max_inflight` caps
  concurrent backend dispatches, `routing.max_waiters` caps the FIFO wait
  queue, and `routing.queue_timeout_s` bounds each wait. Rejections use
  OpenAI-style `503` errors with `code: server_busy` or `code: queue_timeout`.
  Admission is off by default; limits are per process, not cluster-wide.
  `/v1/metrics` exposes an `admission` snapshot.

### Fixed

- The 8 MiB request-body limit now counts bytes at the ASGI receive boundary, so
  a chunked request without `Content-Length` is rejected with `413` before the
  JSON body is built.
- Closing a streaming client aborts the upstream provider stream instead of
  leaving the httpx response and its socket open.

### Changed

- Cloud providers now stream natively. OpenAI-compatible and Anthropic SSE are
  translated chunk by chunk (`cloud_stream`), replacing the single synthetic
  `chat.completion.chunk` that the old fallback emitted.
- `run_stream` applies one commit contract to Ollama and cloud targets. A target
  is only skipped if it fails before the first chunk; an empty stream is a
  retryable failure at that point.

## [0.1.0] - 2026-08-31

First public release of **AIFabric** — a decentralized AI compute fabric that
pools your scattered local GPUs into one OpenAI-compatible endpoint. The fabric
is modality-agnostic; in `0.1.0` the implemented payload is text LLM inference.

### Added

- **Decentralized P2P router.** No coordinator and no control plane. Every node
  is a symmetric peer: it serves local Ollama inference, advertises its own GPU
  state, routes each request across the mesh, and fails over among peers.
- **OpenAI-compatible API.** Drop-in as a `base_url` for existing clients:
  `POST /v1/chat/completions` (streaming and non-streaming),
  `POST /v1/completions`, `GET /v1/models`, plus gateway `GET /health`,
  `GET /status`, `GET /v1/peers`, `POST /v1/announce`.
- **GPU-aware failover.** Local `nvidia-smi` probe with a hysteresis busy/clear
  band (`aifabric/gpu.py`); a saturated node de-ranks itself in favour of an
  idle peer.
- **Deterministic task classification.** A prompt is typed (`simple`, `coding`,
  `code_debug`, `reasoning`, `agent`, `general`) by keyword/scoring heuristics
  (`aifabric/classify.py`), then best-first routing builds an ordered plan.
- **Peer discovery + health.** `PeerRegistry` tracks peers by stable `node_id`,
  with TTL eviction, `/metrics` probe fallback, and announce fan-out
  (`static` / `gossip` / `both` modes).
- **Streaming commit contract.** A stream is only switched before its first
  chunk — the gateway never rewinds a partial SSE stream mid-flight.
- **Cloud fallback.** Optional OpenAI-compatible / Anthropic delegation tried
  after local + peer failure.
- **Security posture.** Non-loopback binds require keys; cluster-key-gated
  control plane; 8 MiB request cap; `trust_env=False` on all outbound clients;
  credentials resolved from the environment only. See [SECURITY.md](SECURITY.md)
  and [docs/security.md](docs/security.md).

### Testing

- **113 tests / ~86% coverage** across config, peers, routing, backends,
  fallback, gpu, classify, cli, app, and agent.

### Packaging

- Sanitized for public open-source release under MIT. CI runs the full suite on
  Python 3.10, 3.11, and 3.12.
