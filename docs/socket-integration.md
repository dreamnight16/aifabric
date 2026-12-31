# Real-socket integration tests

`tests/test_socket_integration.py` and `tests/test_socket_gossip.py` start real
uvicorn servers on ephemeral loopback ports and talk to them with independent
`httpx` TCP clients. They exist for lifecycle behavior that an in-process ASGI
transport cannot exercise. The first file covers admission and streaming:

- the client closing the TCP connection before or after the first SSE byte,
- the gateway noticing the disconnect and releasing its admission slot,
- a paused client applying real TCP backpressure to the upstream,
- a stopped upstream port causing a real connection failure and peer failover.

The second file covers discovery: two gateways configured as each other's seed
peer, each running the real announce loop against the other `/v1/announce`.

The default suite uses a deterministic FastAPI upstream speaking Ollama's
NDJSON format. The [opt-in check](#local-ollama-check) uses real inference.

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
| `test_disconnect_while_queued_never_reaches_backend` | Cancelling queued chat, SSE or text completions frees a queue entry while the first request is still active. A replacement gets that entry. Only the first request and its replacement reach the upstream. |
| `test_disconnect_during_unary_request_closes_upstream` | A client aborts an in-progress chat or text completion. The gateway returns the slot, the upstream sees a closed connection, and a retry succeeds. |
| `test_disconnect_before_first_chunk_releases_slot` | A client opens a stream whose upstream delays the first byte, then closes. The gateway releases the only slot, the upstream generator is closed, and a later request succeeds. |
| `test_disconnect_after_first_chunk_releases_slot` | The client reads the first SSE line from a gated upstream, then closes. The slot and upstream stream are released without waiting for the upstream to finish. |
| `test_saturated_gateway_rejects_immediately_and_recovers` | With one slot and no waiter capacity, a second client receives `503 server_busy` immediately. The upstream request count does not grow, and the slot is usable after the first stream ends. |
| `test_queue_timeout_returns_503_and_recovers` | A full slot plus one waiter produces `503 queue_timeout` after the configured wait. Metrics show `inflight=1`, `waiters=0`, `rejected_timeout=1`, then recover. |
| `test_slow_client_holds_slot_then_releases` | A client that stops reading does not free the slot. A second request waits in the queue rather than being rejected, and both complete once the first client resumes. |
| `test_stopped_self_node_fails_over_to_peer` | After the self node's upstream port is stopped, a coding request and a streaming request both fail over to the peer. The stream ends with `data: [DONE]`. |
| `test_two_gateways_discover_each_other` | Two gateways on their own ports seed each other, run the announce loop, and each `/v1/peers` lists the other as available. A wrong cluster key is rejected on `/v1/peers` and `/v1/announce`. |

The admission/streaming tests bind `port=0`. The gossip test reserves two
ephemeral ports before binding so each gateway can be configured with the
other's address. No test binds port 4000 or depends on a fixed port.

## Run

```bash
# Both real-socket modules
python -m pytest -q tests/test_socket_integration.py tests/test_socket_gossip.py

# Only discovery
python -m pytest -q tests/test_socket_gossip.py

# One case, verbose
python -m pytest -q tests/test_socket_integration.py -k queue_timeout -vv

# Full suite
python -m pytest -q
```

On Windows 11, Python 3.14.3, FastAPI 0.136.1, httpx 0.28.1, uvicorn
0.47.0 and Starlette 1.0.0, all 12 loopback tests passed.

The two warnings are deprecations emitted by the installed `websockets`
package when uvicorn imports its WebSocket protocol; these tests do not use
WebSockets. The clients set `trust_env=False` so a host proxy configuration
cannot intercept or reject the loopback connections.

The tests use bounded polling (10 s for server startup, 5 s for logical
conditions) instead of fixed sleeps where possible. They are still timing
sensitive: a severely overloaded machine may need higher limits.

## Local Ollama check

Use a dedicated loopback Ollama server with the public
[SmolLM2 135M model](https://ollama.com/library/smollm2:135m)
(Apache-2.0, manifest beginning `9077fe9d2ae1`). The explicit test file
stays outside default collection. It never downloads a model or reads an
API key. Run with the server's port, for example in PowerShell:

```powershell
$env:AIFABRIC_TEST_OLLAMA_PORT = '11434'
python -m pytest -qs tests/live_ollama.py
```

With Ollama 0.40.6 on CPU, the direct `/api/chat` request hit its eight-token
limit. Both gateway paths returned identical text and completion counts. The
SSE path emitted nine JSON events followed by one `[DONE]`. Both finish
reasons changed from `stop` before the fix to `length`. Closing a longer
stream after the first event returned the only admission slot and a retry
completed. This checks gateway recovery. It does not measure how soon a
backend scheduler reclaims compute.

## Disconnect and routing boundaries

[ASGI disconnect](https://asgi.readthedocs.io/en/latest/specs/www.html#disconnect-receive-event)
is observed by a single reader after body parsing. The inference task owns
the lease and returns it on completion, error or cancellation. The stream
iterator is closed even if transmission stops during a send. ASGI 2.4
pre-first-byte cancellation and an already disconnected client are exercised
in `test_app_admission.py`. A chat request that waited rebuilds its route
before spending the attempt budget, including availability checks for a
preferred model. An executing stream never changes providers after a chunk.

## Default socket suite boundaries

Real:

- two actual uvicorn servers in separate threads with their own event loops,
- actual TCP listeners on ephemeral ports,
- actual HTTP/1.1 requests and chunked SSE responses through `httpx`,
- the gateway's real admission controller, routing, fallback, and Ollama
  backend adapter,
- actual connection refusal when the self upstream is stopped,
- actual request-generator cancellation when the HTTP client disconnects,
- actual announce requests between two gateways and the cluster-key gate on
  `/v1/announce` and `/v1/peers`.

Simulated:

- the upstream is a FastAPI fake, not Ollama; there is no model, GPU, or
  inference latency,
- node failure is a stopped local listener, not a killed process, machine
  loss, or network partition,
- all traffic is loopback; no WAN latency, packet loss, NAT, TLS, or proxy,
- peer discovery is two loopback gateways, not a multi-host mesh or partition;
- only peer failover is covered; cloud providers and their streaming
  translation are not contacted,
- one machine and one OS per run; IPv6 and non-Windows network stacks are not
  covered by this evidence.

The optional local test adds one CPU model. GPU, cloud and production
network behavior remain unmeasured.
