"""backends 模块测试: 传输层用假 httpx,验证翻译、无拓扑泄露、trust_env=False、错误裁剪。"""

import pytest

import aifabric.backends as backends
from aifabric.backends import (
    Target,
    build_targets_from_plan,
    cloud_chat,
    ollama_stream,
    ollama_typed,
)
from aifabric.errors import BackendError
from aifabric.schemas import ChatCompletionRequest, ChatMessage

# ------------------------------------------------------------------ fake httpx
# A recorder proves the security hardening: clients are built with trust_env=False.
_records = {"clients": [], "post_kwargs": []}


class _Resp:
    def __init__(self, status=200, json=None, text="", lines=None):
        self.status_code = status
        self._json = json if json is not None else {}
        self.text = text
        self._lines = lines if lines is not None else []

    def json(self):
        return self._json

    async def aread(self):
        return self.text.encode()

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _StreamCM:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *a):
        return False


class _AsyncClient:
    """Canned AsyncClient. Behavior injected per-test via _behavior."""

    post_resp = None
    stream_resp = None

    def __init__(self, *, timeout=None, trust_env=None):
        self.timeout = timeout
        self.trust_env = trust_env
        _records["clients"].append({"timeout": timeout, "trust_env": trust_env})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, *, json=None, headers=None, **k):
        _records["post_kwargs"].append({"url": url, "json": json, "headers": headers})
        if isinstance(self.post_resp, Exception):
            raise self.post_resp
        return self.post_resp

    def stream(self, method, url, **k):
        _records["post_kwargs"].append({"url": url, "method": method, **k})
        return _StreamCM(self.stream_resp)


@pytest.fixture(autouse=True)
def _fake_client(monkeypatch):
    _records["clients"].clear()
    _records["post_kwargs"].clear()
    _AsyncClient.post_resp = _Resp(json={"message": {"role": "assistant", "content": "hi"}})
    _AsyncClient.stream_resp = _Resp(lines=["data: {\n", "\n", "})"])
    monkeypatch.setattr("aifabric.backends.httpx.AsyncClient", _AsyncClient)
    yield


def req(model="qwen3.5:9b", **kw):
    return ChatCompletionRequest(
        model=model, messages=[ChatMessage(role="user", content="hi")], **kw
    )


# ------------------------------------------------ build_targets_from_plan
def test_build_targets_from_plan_self_describing():
    plan = [
        {
            "node_id": "AAA",
            "node_key": "self",
            "node_name": "node-a",
            "model": "qwen3.5:9b",
            "kind": "ollama",
            "base": "http://127.0.0.1:11434",
            "api_key": "",
        }
    ]
    ts = build_targets_from_plan(plan)
    assert len(ts) == 1
    assert ts[0].node_id == "AAA"
    assert ts[0].model == "qwen3.5:9b"
    assert ts[0].kind == "ollama"
    assert ts[0].base == "http://127.0.0.1:11434"


def test_build_targets_from_plan_cloud_item():
    plan = [
        {
            "node_id": "",
            "node_key": "cloud:anthropic",
            "node_name": "anthropic",
            "model": "claude-sonnet-5",
            "kind": "anthropic",
            "base": "https://api.anthropic.com/v1",
            "api_key": "k",
        }
    ]
    ts = build_targets_from_plan(plan)
    assert ts[0].kind == "anthropic"
    assert ts[0].api_key == "k"


# ---------------------------------------------------------------- ollama_typed
async def test_ollama_typed_translates_thinking_to_reasoning_content():
    _AsyncClient.post_resp = _Resp(
        json={
            "message": {"role": "assistant", "content": "answer", "thinking": "private cot"},
            "prompt_eval_count": 10,
            "eval_count": 5,
        }
    )
    t = Target(
        node_id="AAA", node_key="self", model="qwen3.5:9b", kind="ollama", base="http://x:11434"
    )
    out = await ollama_typed(t, req(), [ChatMessage(role="user", content="hi")])
    msg = out["choices"][0]["message"]
    assert msg["content"] == "answer"
    assert msg["reasoning_content"] == "private cot"
    assert out["usage"]["total_tokens"] == 15


async def test_ollama_typed_no_topology_leak():
    t = Target(
        node_id="AAA",
        node_key="self",
        node_name="node-a",
        model="qwen3.5:9b",
        kind="ollama",
        base="http://x",
    )
    out = await ollama_typed(t, req(), [ChatMessage(role="user", content="hi")])
    for key in ("node", "backend", "system_fingerprint"):
        assert key not in out, f"topology leak: {key}"


async def test_ollama_typed_trust_env_false_and_timeout():
    t = Target(node_id="AAA", node_key="self", model="qwen3.5:9b", kind="ollama", base="http://x")
    await ollama_typed(t, req(), [ChatMessage(role="user", content="hi")])
    assert _records["clients"][0]["trust_env"] is False
    assert _records["clients"][0]["timeout"] is not None


async def test_ollama_typed_http_error_trimmed():
    _AsyncClient.post_resp = _Resp(status=500, text="oops" * 500)
    t = Target(node_id="AAA", node_key="self", model="qwen3.5:9b", kind="ollama", base="http://x")
    with pytest.raises(BackendError) as e:
        await ollama_typed(t, req(), [ChatMessage(role="user", content="hi")])
    # non-200 from Ollama -> BackendError (default 502), body clipped to 300 chars
    assert e.value.status_code == 502
    assert "HTTP 500" in e.value.message
    assert len(e.value.message) < 2000  # the 2000-char body was clipped


# ---------------------------------------------------------------- ollama_stream
async def test_ollama_stream_yields_chunks_and_final():
    import json as _j

    lines = [
        _j.dumps({"message": {"role": "assistant", "content": "Hello"}, "done": False}),
        _j.dumps({"message": {"role": "assistant", "content": " world"}, "done": False}),
        _j.dumps(
            {
                "message": {"role": "assistant", "content": ""},
                "done": True,
                "eval_count": 3,
                "prompt_eval_count": 2,
            }
        ),
        "",
    ]
    _AsyncClient.stream_resp = _Resp(status=200, lines=lines)
    t = Target(node_id="AAA", node_key="self", model="qwen3.5:9b", kind="ollama", base="http://x")
    chunks = [c async for c in ollama_stream(t, req(), [ChatMessage(role="user", content="hi")])]
    assert chunks[0]["choices"][0]["delta"]["content"] == "Hello"
    assert chunks[1]["choices"][0]["delta"]["content"] == " world"
    last = chunks[-1]
    assert last["choices"][0]["finish_reason"] == "stop"
    assert last.get("usage", {}).get("total_tokens") == 5
    assert "node" not in chunks[0] and "backend" not in chunks[0]


async def test_ollama_token_limit_is_reported_for_both_transports():
    import json

    final = {"done": True, "done_reason": "length", "message": {"content": "last"}}
    _AsyncClient.post_resp = _Resp(json=final)
    _AsyncClient.stream_resp = _Resp(lines=[json.dumps(final)])
    target = Target(node_key="self", model="local", kind="ollama", base="http://x")
    plain = await ollama_typed(target, req(), [])
    chunks = [chunk async for chunk in ollama_stream(target, req(), [])]
    assert plain["choices"][0]["finish_reason"] == "length"
    assert chunks[0]["choices"][0]["delta"]["content"] == "last"
    assert chunks[-1]["choices"][0]["finish_reason"] == "length"


@pytest.mark.parametrize("bad_frame", ['{"error":"backend unavailable"}', "{", "null"])
async def test_ollama_error_frame_cannot_commit_a_stream(bad_frame):
    _AsyncClient.stream_resp = _Resp(lines=[bad_frame, '{"done":true}'])
    target = Target(node_key="self", model="local", kind="ollama", base="http://x")
    with pytest.raises(BackendError):
        async for _ in ollama_stream(target, req(), []):
            pytest.fail("emitted a chunk before detecting an invalid frame")


async def test_ollama_stream_non200_raises():
    _AsyncClient.stream_resp = _Resp(status=502, text="bad gateway")
    t = Target(node_id="AAA", node_key="self", model="qwen3.5:9b", kind="ollama", base="http://x")
    with pytest.raises(BackendError):
        async for _ in ollama_stream(t, req(), [ChatMessage(role="user", content="hi")]):
            pass


async def test_ollama_stream_eof_without_done_raises():
    """An Ollama socket that closes before done:true is a truncated stream."""
    import json as _j

    _AsyncClient.stream_resp = _Resp(
        status=200,
        lines=[
            _j.dumps({"message": {"role": "assistant", "content": "partial"}, "done": False}),
        ],
    )
    t = Target(node_id="AAA", node_key="self", model="qwen3.5:9b", kind="ollama", base="http://x")
    chunks = []
    with pytest.raises(BackendError) as e:
        async for chunk in ollama_stream(t, req(), [ChatMessage(role="user", content="hi")]):
            chunks.append(chunk)
    assert "done:true" in e.value.message
    assert len(chunks) == 1
    assert chunks[-1]["choices"][0]["finish_reason"] is None


# ---------------------------------------------------------------- cloud_stream
def _sse(*events):
    lines = []
    for event in events:
        lines.append("data: " + event)
        lines.append("")
    return lines


async def test_cloud_stream_openai_forwards_chunks():
    _AsyncClient.stream_resp = _Resp(
        status=200,
        lines=_sse(
            '{"id":"c1","choices":[{"index":0,"delta":{"role":"assistant","content":"Hel"},"finish_reason":null}]}',
            '{"id":"c1","choices":[{"index":0,"delta":{"content":"lo"},"finish_reason":"stop"}]}',
            "[DONE]",
        ),
    )
    t = Target(
        node_key="cloud:deepseek",
        node_name="deepseek",
        model="deepseek-chat",
        kind="openai",
        base="https://api.deepseek.com/v1",
        api_key="k",
    )
    chunks = [
        c async for c in backends.cloud_stream(t, req(), [ChatMessage(role="user", content="hi")])
    ]
    assert "".join(c["choices"][0]["delta"].get("content", "") for c in chunks) == "Hello"
    assert chunks[0]["object"] == "chat.completion.chunk"
    assert chunks[0]["model"] == "deepseek-chat"
    sent = _records["post_kwargs"][0]
    assert sent["json"]["stream"] is True
    assert sent["headers"]["Authorization"] == "Bearer k"
    assert _records["clients"][0]["trust_env"] is False


async def test_cloud_stream_openai_non200_raises_before_first_chunk():
    _AsyncClient.stream_resp = _Resp(status=429, text="rate limited")
    t = Target(
        node_key="cloud:deepseek",
        node_name="deepseek",
        model="deepseek-chat",
        kind="openai",
        base="https://api.deepseek.com/v1",
        api_key="k",
    )
    with pytest.raises(BackendError) as e:
        async for _ in backends.cloud_stream(t, req(), [ChatMessage(role="user", content="hi")]):
            pass
    assert "429" in e.value.message


async def test_cloud_stream_openai_eof_without_terminator_raises():
    """No [DONE] and no finish_reason means the upstream stream was cut off."""
    _AsyncClient.stream_resp = _Resp(
        status=200,
        lines=_sse(
            '{"choices":[{"index":0,"delta":{"content":"x"},"finish_reason":null}]}',
        ),
    )
    t = Target(
        node_key="cloud:deepseek",
        node_name="deepseek",
        model="deepseek-chat",
        kind="openai",
        base="https://api.deepseek.com/v1",
        api_key="k",
    )
    chunks = []
    with pytest.raises(BackendError) as e:
        async for chunk in backends.cloud_stream(
            t, req(), [ChatMessage(role="user", content="hi")]
        ):
            chunks.append(chunk)
    assert "[DONE]" in e.value.message
    assert len(chunks) == 1
    assert chunks[-1]["choices"][0]["finish_reason"] is None


async def test_cloud_stream_openai_adds_finish_when_upstream_omits_it():
    _AsyncClient.stream_resp = _Resp(
        status=200,
        lines=_sse(
            '{"choices":[{"index":0,"delta":{"content":"x"},"finish_reason":null}]}',
            "[DONE]",
        ),
    )
    t = Target(
        node_key="cloud:deepseek",
        node_name="deepseek",
        model="deepseek-chat",
        kind="openai",
        base="https://api.deepseek.com/v1",
        api_key="k",
    )
    chunks = [
        c async for c in backends.cloud_stream(t, req(), [ChatMessage(role="user", content="hi")])
    ]
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert chunks[-1]["choices"][0]["delta"] == {}


async def test_cloud_stream_anthropic_maps_text_and_usage():
    _AsyncClient.stream_resp = _Resp(
        status=200,
        lines=_sse(
            '{"type":"message_start","message":{"usage":{"input_tokens":4}}}',
            '{"type":"content_block_delta","index":0,"delta":{"type":"text_delta",'
            '"text":"claude says"}}',
            '{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":3}}',
            '{"type":"message_stop"}',
        ),
    )
    t = Target(
        node_key="cloud:anthropic",
        node_name="anthropic",
        model="claude-sonnet-5",
        kind="anthropic",
        base="https://api.anthropic.com/v1",
        api_key="k",
    )
    chunks = [
        c
        async for c in backends.cloud_stream(
            t,
            req(),
            [ChatMessage(role="system", content="sys"), ChatMessage(role="user", content="hi")],
        )
    ]
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    assert chunks[1]["choices"][0]["delta"]["content"] == "claude says"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert chunks[-1]["usage"]["total_tokens"] == 7
    sent = _records["post_kwargs"][0]
    assert sent["json"]["stream"] is True
    assert sent["json"]["system"] == "sys"
    assert sent["headers"]["x-api-key"] == "k"


async def test_cloud_stream_anthropic_eof_without_message_stop_raises():
    """A missing message_stop is a truncated Anthropic stream, even after text."""
    _AsyncClient.stream_resp = _Resp(
        status=200,
        lines=_sse(
            '{"type":"message_start","message":{"usage":{"input_tokens":4}}}',
            '{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"partial"}}',
        ),
    )
    t = Target(
        node_key="cloud:anthropic",
        node_name="anthropic",
        model="claude-sonnet-5",
        kind="anthropic",
        base="https://api.anthropic.com/v1",
        api_key="k",
    )
    chunks = []
    with pytest.raises(BackendError) as e:
        async for chunk in backends.cloud_stream(
            t, req(), [ChatMessage(role="user", content="hi")]
        ):
            chunks.append(chunk)
    assert "message_stop" in e.value.message
    assert len(chunks) == 2
    assert chunks[-1]["choices"][0]["finish_reason"] is None


async def test_cloud_stream_missing_key_raises():
    t = Target(
        node_key="cloud:deepseek",
        node_name="deepseek",
        model="m",
        kind="openai",
        base="https://api.deepseek.com/v1",
        api_key="",
    )
    with pytest.raises(BackendError):
        async for _ in backends.cloud_stream(t, req(), [ChatMessage(role="user", content="hi")]):
            pass


# ---------------------------------------------------------------- cloud_chat
async def test_cloud_chat_missing_key_raises():
    t = Target(
        node_key="cloud:anthropic",
        node_name="anthropic",
        model="m",
        kind="anthropic",
        base="http://x",
        api_key="",
    )
    with pytest.raises(BackendError):
        await cloud_chat(t, req(), [ChatMessage(role="user", content="hi")])


async def test_cloud_openai_sends_auth_header_and_trust_env():
    _AsyncClient.post_resp = _Resp(
        json={
            "id": "x",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2},
        }
    )
    t = Target(
        node_key="cloud:deepseek",
        node_name="deepseek",
        model="deepseek-chat",
        kind="openai",
        base="https://api.deepseek.com/v1",
        api_key="k",
    )
    out = await cloud_chat(t, req(), [ChatMessage(role="user", content="hi")])
    sent = _records["post_kwargs"][0]
    assert sent["headers"]["Authorization"] == "Bearer k"
    assert _records["clients"][0]["trust_env"] is False
    assert out["choices"][0]["message"]["content"] == "ok"


async def test_anthropic_chat_maps_system_and_usage():
    _AsyncClient.post_resp = _Resp(
        json={
            "content": [{"type": "text", "text": "claude says"}],
            "usage": {"input_tokens": 4, "output_tokens": 3},
        }
    )
    t = Target(
        node_key="cloud:anthropic",
        node_name="anthropic",
        model="claude-sonnet-5",
        kind="anthropic",
        base="https://api.anthropic.com/v1",
        api_key="k",
    )
    out = await cloud_chat(
        t,
        req(),
        [ChatMessage(role="system", content="sys"), ChatMessage(role="user", content="hi")],
    )
    assert out["choices"][0]["message"]["content"] == "claude says"
    assert out["usage"]["total_tokens"] == 7
    # anthropic client must never trust a system proxy either
    assert _records["clients"][0]["trust_env"] is False
