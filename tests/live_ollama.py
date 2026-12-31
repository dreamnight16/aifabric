"""Opt-in loopback test. See docs/socket-integration.md for model and command."""

import json
import os

import httpx
from test_socket_integration import Gateway, admission_state, no_inflight, serve, wait_until

MODEL = "smollm2:135m"
MESSAGES = [{"role": "user", "content": "Name ten cities, one per line."}]


async def test_local_ollama_length_and_sse_parity(monkeypatch):
    port = int(os.environ["AIFABRIC_TEST_OLLAMA_PORT"])
    if not 1 <= port <= 65535:
        raise ValueError("set AIFABRIC_TEST_OLLAMA_PORT to a local test server port")
    monkeypatch.delenv("AIFABRIC_API_KEY", raising=False)
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=60
    ) as direct:
        version = (await direct.get("/api/version")).raise_for_status().json()["version"]
        models = (await direct.get("/api/tags")).raise_for_status().json()["models"]
        digest = next(item["digest"] for item in models if item["name"] == MODEL)
        assert digest.startswith("9077fe9d2ae1"), "unexpected SmolLM2 revision"
        raw = await direct.post(
            "/api/chat",
            json={
                "model": MODEL,
                "messages": MESSAGES,
                "stream": False,
                "options": {"num_predict": 8, "temperature": 0},
            },
        )
        native = raw.raise_for_status().json()
        assert native["done_reason"] == "length" and native["eval_count"] == 8

    gateway = Gateway(port, self_model=MODEL, max_inflight=1, max_waiters=1)
    body = {"messages": MESSAGES, "model": "auto", "temperature": 0, "max_tokens": 8}
    with serve(gateway.app) as server:
        async with httpx.AsyncClient(base_url=server.url, trust_env=False, timeout=60) as client:
            path = "/v1/chat/completions"
            reply = (await client.post(path, json=body)).raise_for_status().json()
            async with client.stream("POST", path, json={**body, "stream": True}) as response:
                response.raise_for_status()
                events = [
                    line[6:] async for line in response.aiter_lines() if line.startswith("data: ")
                ]
            assert events[-1] == "[DONE]" and events.count("[DONE]") == 1
            chunks = [json.loads(line) for line in events[:-1]]
            assert len({c["id"] for c in chunks}) == 1
            text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
            choices = reply["choices"][0], chunks[-1]["choices"][0]
            assert text == choices[0]["message"]["content"] == native["message"]["content"]
            assert all(c["choices"][0]["finish_reason"] is None for c in chunks[:-1])
            assert reply["usage"]["completion_tokens"] == 8
            assert chunks[-1]["usage"]["completion_tokens"] == 8
            await wait_until(lambda: no_inflight(client))
            reasons = [c["finish_reason"] for c in choices]
            print(f"Ollama {version} {MODEL} {digest[:12]} chunks={len(chunks)} finish={reasons}")
            assert reasons == [native["done_reason"]] * 2

            longer = {**body, "stream": True, "max_tokens": 128}
            async with client.stream("POST", path, json=longer) as response:
                response.raise_for_status()
                first = await anext(response.aiter_lines())
                assert first.startswith("data: ") and "[DONE]" not in first
                assert (await admission_state(client))["inflight"] == 1
            await wait_until(lambda: no_inflight(client))
            retry = (await client.post(path, json=body)).raise_for_status().json()
            assert retry["choices"][0]["message"]["content"] == text
            await wait_until(lambda: no_inflight(client))
