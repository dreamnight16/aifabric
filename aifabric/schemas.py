"""OpenAI-compatible request schemas for the Gateway.

We accept the standard OpenAI ChatCompletion request shape so that any
OpenAI-compatible client / library can point at this gateway. A few
non-standard fields (`task`, `prefer`) let callers bypass heuristics,
which is useful for the 4th-router logic.
"""
from __future__ import annotations

from typing import Any, List, Optional, Union

from pydantic import BaseModel, Field


class ChatMessage(BaseModel):
    role: str
    content: Any = None  # str | List[content parts]
    name: Optional[str] = None


class ChatCompletionRequest(BaseModel):
    model: str = "auto"
    messages: List[ChatMessage] = Field(default_factory=list)
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    max_tokens: Optional[int] = None
    n: int = 1
    stream: bool = False
    stop: Optional[Union[str, List[str]]] = None
    tools: Optional[List[Any]] = None
    tool_choice: Optional[Any] = None

    # --- non-standard routing hints ---
    task: Optional[str] = None       # override classification: simple/coding/reasoning/code_debug/agent/general
    prefer: Optional[str] = None     # explicit target: e.g. "backup", "primary", "4b", "9b", model name


class CompletionRequest(BaseModel):
    model: str = "auto"
    prompt: Union[str, List[Any]] = ""
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    max_tokens: Optional[int] = None
    stream: bool = False
    stop: Optional[Union[str, List[str]]] = None
