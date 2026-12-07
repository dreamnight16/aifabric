"""OpenAI-compatible request schemas for the Gateway.

We accept the standard OpenAI ChatCompletion request shape so that any
OpenAI-compatible client / library can point at this gateway. A few
non-standard fields (`task`, `prefer`) let callers bypass heuristics,
which is useful for the 4th-router logic.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class ChatMessage(BaseModel):
    role: str
    content: Any = None  # str | List[content parts]
    name: str | None = None


class ChatCompletionRequest(BaseModel):
    model: str = "auto"
    messages: list[ChatMessage] = Field(default_factory=list)
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None
    n: int = 1
    stream: bool = False
    stop: str | list[str] | None = None
    tools: list[Any] | None = None
    tool_choice: Any | None = None

    # --- non-standard routing hints ---
    task: str | None = (
        None  # override classification: simple/coding/reasoning/code_debug/agent/general
    )
    prefer: str | None = None  # explicit target: e.g. "backup", "primary", "4b", "9b", model name


class CompletionRequest(BaseModel):
    model: str = "auto"
    prompt: str | list[Any] = ""
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None
    stream: bool = False
    stop: str | list[str] | None = None
