"""The LLM provider abstraction: request/response types, errors and the protocol.

The orchestrator talks to an :class:`LLMProvider`; it never imports an SDK.
Content blocks travel in the Messages API wire shape (plain dicts), so an
assistant turn can be sent back exactly as received - thinking blocks and their
signatures included (preserved thinking requires the history to be append-only
and byte-identical).

Implementations:

* :class:`app.agent.anthropic_provider.AnthropicProvider` - the Anthropic Messages API.
* :class:`app.agent.scripted_provider.ScriptedProvider` - deterministic scripted
  responses for tests and replays; no network, no cost.
"""

from __future__ import annotations

import copy
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

ContentBlock = dict[str, Any]
Message = dict[str, Any]

KNOWN_BLOCK_TYPES = frozenset({"text", "thinking", "redacted_thinking", "tool_use", "fallback"})
STOP_REASONS = frozenset({"end_turn", "max_tokens", "stop_sequence", "tool_use", "pause_turn", "refusal"})


@dataclass(frozen=True)
class ProviderRequest:
    """One Messages API call. ``system`` and ``tools`` are frozen for the whole call."""

    system: str
    messages: Sequence[Message]
    tools: Sequence[dict[str, Any]]
    max_tokens: int

    def snapshot(self) -> dict[str, Any]:
        """A deep copy (what was sent), for audits and tests."""
        return {"system": self.system, "messages": copy.deepcopy(list(self.messages)),
                "tools": copy.deepcopy(list(self.tools)), "max_tokens": self.max_tokens}


@dataclass(frozen=True)
class ProviderUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0


@dataclass(frozen=True)
class ProviderResponse:
    content: list[ContentBlock]
    stop_reason: str | None
    usage: ProviderUsage = field(default_factory=ProviderUsage)
    model: str | None = None
    request_id: str | None = None
    latency_ms: int = 0
    refusal_category: str | None = None
    served_by_fallback: bool = False      # a refusal-fallback model produced this response
    requested_model: str | None = None    # the model the request named (``model`` is the one that answered)
    attempts: int = 1                     # model attempts behind this response (more than 1 after a fallback)
    fallback_trigger: str | None = None   # refusal category that triggered the fallback, if reported


class ProviderErrorCode(StrEnum):
    NOT_CONFIGURED = "NOT_CONFIGURED"
    AUTHENTICATION = "AUTHENTICATION"
    PERMISSION = "PERMISSION"
    BAD_REQUEST = "BAD_REQUEST"
    RATE_LIMITED = "RATE_LIMITED"
    OVERLOADED = "OVERLOADED"
    SERVER_ERROR = "SERVER_ERROR"
    TIMEOUT = "TIMEOUT"
    CONNECTION = "CONNECTION"
    HTTP_ERROR = "HTTP_ERROR"
    MALFORMED_RESPONSE = "MALFORMED_RESPONSE"
    MODEL_REFUSAL = "MODEL_REFUSAL"
    SCRIPT_EXHAUSTED = "SCRIPT_EXHAUSTED"
    UNKNOWN = "UNKNOWN"


RETRYABLE_CODES = frozenset({ProviderErrorCode.RATE_LIMITED, ProviderErrorCode.OVERLOADED,
                             ProviderErrorCode.SERVER_ERROR, ProviderErrorCode.TIMEOUT,
                             ProviderErrorCode.CONNECTION})


class ProviderError(Exception):
    """A failed provider call. ``message`` never contains credentials or prompt text."""

    def __init__(self, code: ProviderErrorCode, message: str, *, request_id: str | None = None,
                 status_code: int | None = None) -> None:
        super().__init__(f"{code.value}: {message}")
        self.code = code
        self.message = message
        self.request_id = request_id
        self.status_code = status_code

    @property
    def retryable(self) -> bool:
        return self.code in RETRYABLE_CODES


@runtime_checkable
class LLMProvider(Protocol):
    name: str
    model: str | None

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        """One model response. Raises :class:`ProviderError`; never returns partial garbage."""
        ...


def validate_response(response: ProviderResponse) -> None:
    """Reject a response whose shape the orchestrator cannot trust (raises MALFORMED_RESPONSE)."""

    def bad(why: str) -> ProviderError:
        return ProviderError(ProviderErrorCode.MALFORMED_RESPONSE, why, request_id=response.request_id)

    if not isinstance(response.content, list):
        raise bad("content is not a list")
    if response.stop_reason is not None and response.stop_reason not in STOP_REASONS:
        raise bad(f"unknown stop_reason {response.stop_reason!r}")
    seen_ids: set[str] = set()
    for block in response.content:
        if not isinstance(block, dict) or not isinstance(block.get("type"), str):
            raise bad("a content block has no type")
        kind = block["type"]
        if kind == "text" and not isinstance(block.get("text"), str):
            raise bad("text block without text")
        if kind == "tool_use":
            if not isinstance(block.get("id"), str) or not block["id"]:
                raise bad("tool_use block without id")
            if not isinstance(block.get("name"), str):
                raise bad("tool_use block without name")
            if block["id"] in seen_ids:
                raise bad("duplicate tool_use id")
            seen_ids.add(block["id"])
            # A non-object input is passed on as-is: the tool registry rejects it as an error result.
    if response.stop_reason == "tool_use" and not seen_ids:
        raise bad("stop_reason tool_use without a tool_use block")


def echo_content(content: list[ContentBlock]) -> list[ContentBlock]:
    """The assistant content to keep in the history (and the only tool calls to act on).

    Unchanged, except after a server-side refusal fallback: thinking, redacted
    thinking and tool_use blocks that come *before* the last ``fallback`` block
    belong to the declined attempt and are omitted (the ``fallback`` block itself
    stays where it is), as the API requires when the turn is sent back.
    """
    last_fallback = max((i for i, b in enumerate(content) if b.get("type") == "fallback"), default=None)
    if last_fallback is None:
        return list(content)
    dropped = {"thinking", "redacted_thinking", "tool_use"}
    return [b for i, b in enumerate(content) if i >= last_fallback or b.get("type") not in dropped]
