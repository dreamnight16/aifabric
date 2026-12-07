"""fallback 模块测试: 逐目标退化、流提交契约(一旦吐字不回退)、失败标记。"""

import pytest

from aifabric import fallback as fb
from aifabric.backends import Target, _iter_sse_data
from aifabric.errors import NoBackendAvailable
from aifabric.schemas import ChatCompletionRequest, ChatMessage


class RegistryStub:
    """记录 mark_failed 的多前端替身。"""

    def __init__(self):
        self.failed = []

    def mark_failed(self, label):
        self.failed.append(label)


def tgt(key, kind="ollama", model="m"):
    return Target(node_id=key, node_key=key, node_name=key, model=model, kind=kind, base="http://x")


def req():
    return ChatCompletionRequest(model="m", messages=[ChatMessage(role="user", content="hi")])


RESULT = {
    "id": "x",
    "object": "chat.completion",
    "model": "m",
    "choices": [
        {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
    ],
    "usage": {"total_tokens": 3},
}


# ------------------------------------------------------------- dispatch_chat
async def test_dispatch_ollama_dispatches_to_ollama(monkeypatch):
    async def fake(target, req, messages):
        return RESULT, None

    monkeypatch.setattr("aifabric.fallback.ollama_typed", fake)
    out, _ = await fb.dispatch_chat(tgt("a", kind="ollama"), req(), [])
    assert out["choices"][0]["message"]["content"] == "ok"


async def test_dispatch_non_ollama_dispatches_to_cloud(monkeypatch):
    async def fake(target, req, messages):
        return RESULT, None

    monkeypatch.setattr("aifabric.fallback.cloud_chat", fake)
    _out, _ = await fb.dispatch_chat(tgt("cloud:x", kind="openai"), req(), [])


# ---------------------------------------------------------------- run_chat
async def test_run_chat_first_success(monkeypatch):
    async def fake(target, req, messages):
        return RESULT

    monkeypatch.setattr("aifabric.fallback.dispatch_chat", fake)
    reg = RegistryStub()
    out, used = await fb.run_chat([tgt("a"), tgt("b")], req(), [], reg)
    assert out["choices"][0]["message"]["content"] == "ok"
    assert used.node_id == "a"
    assert reg.failed == []


async def test_run_chat_falls_through_and_marks_failed(monkeypatch):
    calls = []

    async def fake(target, req, messages):
        calls.append(target.node_id)
        if target.node_id == "a":
            raise fb.BackendError("boom")
        return RESULT, None

    monkeypatch.setattr("aifabric.fallback.dispatch_chat", fake)
    reg = RegistryStub()
    _outs, used = await fb.run_chat([tgt("a"), tgt("b")], req(), [], reg)
    assert used.node_id == "b"
    assert reg.failed == ["a"]  # only ollama targets mark failed


async def test_run_chat_all_fail_raises(monkeypatch):
    async def fake(target, req, messages):
        raise fb.BackendError("dead")

    monkeypatch.setattr("aifabric.fallback.dispatch_chat", fake)
    reg = RegistryStub()
    with pytest.raises(NoBackendAvailable) as e:
        await fb.run_chat([tgt("a"), tgt("b")], req(), [], reg)
    assert "dead" in str(e.value)
    assert reg.failed == ["a", "b"]


async def test_run_chat_non_retryable_propagates(monkeypatch):
    async def fake(target, req, messages):
        raise ValueError("translation bug")

    monkeypatch.setattr("aifabric.fallback.dispatch_chat", fake)
    reg = RegistryStub()
    with pytest.raises(ValueError):  # not swallowed as "peer down"
        await fb.run_chat([tgt("a")], req(), [], reg)


# ------------------------------------------------------------ SSE parsing
async def test_iter_sse_data_joins_multiline_payloads():
    from tests.test_backends import _Resp

    resp = _Resp(lines=['data: {"a":', "data: 1}", "", ": keepalive", "data: [DONE]", ""])
    out = [d async for d in _iter_sse_data(resp)]
    assert out == ['{"a":\n1}', "[DONE]"]


# ---------------------------------------------------------------- run_stream
async def test_run_stream_ollama_commits_after_first_chunk(monkeypatch):
    async def gen(target, req, messages):
        # ollama_stream yields bare chunk dicts (not tuples); a drop after the
        # first chunk must not let us switch to another target.
        yield {"choices": [{"index": 0, "delta": {"content": "a"}, "finish_reason": None}]}
        raise RuntimeError("mid-stream network drop")

    monkeypatch.setattr("aifabric.fallback.ollama_stream", gen)
    reg = RegistryStub()
    chunks = []
    with pytest.raises(RuntimeError):
        async for c, _ in fb.run_stream([tgt("a"), tgt("b")], req(), [], reg):
            chunks.append(c)
    assert len(chunks) == 1  # stream committed, no fall-through even though b exists


async def test_run_stream_non_ollama_uses_real_stream(monkeypatch):
    async def fake(target, req, messages):
        yield {
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"content": "ok"}}],
        }

    monkeypatch.setattr("aifabric.fallback.cloud_stream", fake)
    reg = RegistryStub()
    out = [c async for c, _ in fb.run_stream([tgt("cloud:x", kind="openai")], req(), [], reg)]
    assert out[0]["object"] == "chat.completion.chunk"
    assert out[0]["choices"][0]["delta"]["content"] == "ok"


async def test_run_stream_cloud_commits_after_first_chunk(monkeypatch):
    calls = []

    async def fake(target, req, messages):
        calls.append(target.node_key)
        yield {"choices": [{"index": 0, "delta": {"content": "a"}}]}
        raise fb.BackendError("cloud dropped")

    monkeypatch.setattr("aifabric.fallback.cloud_stream", fake)
    seen = []
    with pytest.raises(fb.BackendError):
        async for chunk, _ in fb.run_stream(
            [tgt("cloud:x", kind="openai"), tgt("cloud:y", kind="openai")],
            req(),
            [],
            RegistryStub(),
        ):
            seen.append(chunk)
    assert len(seen) == 1
    assert calls == ["cloud:x"]  # committed after the first chunk, no fallback


async def test_run_stream_cloud_falls_through_before_first_chunk(monkeypatch):
    async def fake(target, req, messages):
        if target.node_key == "cloud:x":
            raise fb.BackendError("down")
        yield {"choices": [{"index": 0, "delta": {"content": "ok"}}]}

    monkeypatch.setattr("aifabric.fallback.cloud_stream", fake)
    out = [
        c
        async for c, _ in fb.run_stream(
            [tgt("cloud:x", kind="openai"), tgt("cloud:y", kind="openai")],
            req(),
            [],
            RegistryStub(),
        )
    ]
    assert out[0]["choices"][0]["delta"]["content"] == "ok"


async def test_run_stream_falls_through_before_first_chunk(monkeypatch):
    """A target that fails before its first chunk is skipped and marked down."""

    async def gen(target, req, messages):
        if target.node_id == "a":
            raise fb.BackendError("down")
        yield {"choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": None}]}

    monkeypatch.setattr("aifabric.fallback.ollama_stream", gen)
    reg = RegistryStub()
    out = [c async for c, _ in fb.run_stream([tgt("a"), tgt("b")], req(), [], reg)]
    assert len(out) == 1
    assert out[0]["choices"][0]["delta"]["content"] == "ok"
    assert reg.failed == ["a"]


async def test_run_stream_closes_upstream_when_consumer_stops(monkeypatch):
    """Closing the outer stream (client gone) must close the upstream generator."""
    state = {"closed": False}

    async def gen(target, req, messages):
        try:
            yield {"choices": [{"index": 0, "delta": {"content": "a"}}]}
            yield {"choices": [{"index": 0, "delta": {"content": "b"}}]}
        finally:
            state["closed"] = True

    monkeypatch.setattr("aifabric.fallback.ollama_stream", gen)
    stream = fb.run_stream([tgt("a")], req(), [], RegistryStub())
    first = await stream.__anext__()
    assert first[0]["choices"][0]["delta"]["content"] == "a"
    await stream.aclose()
    assert state["closed"] is True


async def test_run_stream_all_fail_raises(monkeypatch):
    async def gen(target, req, messages):
        raise fb.BackendError("all down")
        yield None  # pragma: no cover

    monkeypatch.setattr("aifabric.fallback.ollama_stream", gen)
    with pytest.raises(NoBackendAvailable):
        async for _ in fb.run_stream([tgt("a")], req(), [], RegistryStub()):
            pass
