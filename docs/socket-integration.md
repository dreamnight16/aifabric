# Real-socket integration tests

`tests/test_socket_integration.py` starts real uvicorn servers on
ephemeral loopback ports and talks to them with independent `httpx` TCP clients.
It exists for the admission and streaming lifecycle behavior that an in-process
ASGI transport cannot exercise:

- the client closing the TCP connection before or after the first SSE byte,
- the gateway noticing the disconnect and releasing its admission slot,
- a paused client applying real TCP backpressure to the upstream,
- a stopped upstream port causing a real connection failure and peer failover.

The upstream is a small FastAPI app that speaks Ollama's NDJSON shape. It is
deliberately deterministic: it is not a real Ollama process, GPU, or model.

## Why not TestClient or ASGITransport

`tests/test_app_admission.py` and `tests/test_admission.py` call the app
through an in-process ASGI transport and, in several cases, replace
`run_chat`/`run_stream` with stubs. That covers ordering and admission logic,
but it never opens a socket, never sends a TCP reset, and cannot reproduce
socket backpressure. The tests in this module keep the real app and the real
backend adapters, and only the upstream server is fake.

## Coverage

| Test | What it proves |
| --- | --- |
| `test_disconnect_before_first_chunk_releases_slot` | A client opens a stream whose upstream delays the first byte, then closes. The gateway releases the only slot, the upstream generator is closed, and a later request succeeds. |
| `test_disconnect_after_first_chunk_releases_slot` | The client reads the first SSE line from a gated upstream, then closes. The slot and upstream stream are released without waiting for the upstream to finish. |
| `test_saturated_gateway_rejects_immediately_and_recovers` | With one slot and no waiter capacity, a second client receives `503 server_busy` immediately. The upstream request count does not grow, and the slot is usable after the first stream ends. |
| `test_queue_timeout_returns_503_and_recovers` | A full slot plus one waiter produces `503 queue_timeout` after the configured wait. Metrics show `inflight=1`, `waiters=0`, `rejected_timeout=1`, then recover. |
| `test_slow_client_holds_slot_then_releases` | A client that stops reading does not free the slot. A second request waits in the queue rather than being rejected, and both complete once the first client resumes. |
| `test_stopped_self_node_fails_over_to_peer` | After the self node's upstream port is stopped, a coding request and a streaming request both fail over to the peer. The stream ends with `data: [DONE]`. |

All tests use `port=0`; no test binds port 4000 or depends on a fixed port.

## Run

```bash
# Only the real-socket tests
python -m pytest -q tests/test_socket_integration.py

# One case, verbose
python -m pytest -q tests/test_socket_integration.py -k queue_timeout -vv

# Full suite
python -m pytest -q
```

Windows, Python 3.14.3, FastAPI 0.136.1, httpx 0.28.1, uvicorn 0.47.0,
Starlette 1.0.0:

```text
$ python -m pytest -q tests/test_socket_integration.py
......                                                                   [100%]
6 passed, 2 warnings in 17.93s
```

The two warnings are deprecations emitted by the installed `websockets`
package when uvicorn imports its WebSocket protocol; these tests do not use
WebSockets. The clients set `trust_env=False` so a host proxy configuration
cannot intercept or reject the loopback connections.

The tests use bounded polling (10 s for server startup, 5 s for logical
conditions) instead of fixed sleeps where possible. They are still timing
sensitive: a severely overloaded machine may need higher limits.

## What is real, and what is simulated

Real:

- two actual uvicorn servers in separate threads with their own event loops,
- actual TCP listeners on ephemeral ports,
- actual HTTP/1.1 requests and chunked SSE responses through `httpx`,
- the gateway's real admission controller, routing, fallback, and Ollama
  backend adapter,
- actual connection refusal when the self upstream is stopped,
- actual request-generator cancellation when the HTTP client disconnects.

Simulated:

- the upstream is a FastAPI fake, not Ollama; there is no model, GPU, or
  inference latency,
- node failure is a stopped local listener, not a killed process, machine
  loss, or network partition,
- all traffic is loopback; no WAN latency, packet loss, NAT, TLS, or proxy,
- only peer failover is covered; cloud providers and their streaming
  translation are not contacted,
- one machine and one OS per run; IPv6 and non-Windows network stacks are not
  covered by this evidence.

These tests are evidence for the gateway's socket-level lifecycle, not for
real Ollama, real GPU inference, real cloud provider behavior, or a production
network.
