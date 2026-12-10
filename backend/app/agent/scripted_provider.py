"""A deterministic, scripted LLM provider for tests, scenario replays and offline demos.

It plays back a fixed list of model responses - text, tool calls, thinking
blocks, refusals or provider errors - and records every request it receives, so
tests can assert what the model was shown (for example, that a confirmation
token never appears) and that the history only ever grows (append-only).

Nothing here calls a network. Results obtained with it are SIMULATED: they
exercise the orchestrator, guards, tools and database, not a real model's
judgement.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from app.agent.provider import (
    ContentBlock,
    ProviderError,
    ProviderErrorCode,
    ProviderRequest,
    ProviderResponse,
    ProviderUsage,
)

_ids = itertools.count(1)


@dataclass(frozen=True)
class ScriptedResponse:
    content: list[ContentBlock]
    stop_reason: str | None = None          # None: tool_use if there is a tool call, else end_turn
    refusal_category: str | None = None


ScriptStep = ScriptedResponse | ProviderError | Callable[[ProviderRequest], "ScriptedResponse | ProviderError"]


def say(text: str, *, thinking: bool = False) -> ScriptedResponse:
    """A final text reply (optionally preceded by an omitted-thinking block, as Opus 5.5 returns)."""
    blocks: list[ContentBlock] = []
    if thinking:
        blocks.append({"type": "thinking", "thinking": "", "signature": f"scripted-signature-{next(_ids)}"})
    blocks.append({"type": "text", "text": text})
    return ScriptedResponse(blocks)


def call(name: str, /, **arguments: Any) -> ScriptedResponse:
    """One tool call."""
    return calls((name, arguments))


def calls(*tool_calls: tuple[str, Any], text: str | None = None) -> ScriptedResponse:
    """Several tool calls in one response (parallel tool use), optionally after a text block."""
    blocks: list[ContentBlock] = [{"type": "thinking", "thinking": "", "signature": f"scripted-signature-{next(_ids)}"}]
    if text:
        blocks.append({"type": "text", "text": text})
    for name, arguments in tool_calls:
        blocks.append({"type": "tool_use", "id": f"toolu_scripted_{next(_ids):04d}", "name": name,
                       "input": arguments})
    return ScriptedResponse(blocks)


def refuse(category: str = "cyber") -> ScriptedResponse:
    return ScriptedResponse([], stop_reason="refusal", refusal_category=category)


def last_tool_result(request: ProviderRequest, tool_name: str | None = None) -> dict[str, Any]:
    """The newest tool result in ``request`` (parsed JSON), optionally for one tool name."""
    names: dict[str, str] = {}
    for message in request.messages:
        if message.get("role") == "assistant" and isinstance(message.get("content"), list):
            for block in message["content"]:
                if block.get("type") == "tool_use":
                    names[block["id"]] = block["name"]
    for message in reversed(request.messages):
        if message.get("role") != "user" or not isinstance(message.get("content"), list):
            continue
        for block in reversed(message["content"]):
            if block.get("type") == "tool_result" and (tool_name is None
                                                         or names.get(block["tool_use_id"]) == tool_name):
                return json.loads(block["content"])
    raise LookupError(f"no tool result{' for ' + tool_name if tool_name else ''} in the request")


def say_readback(prefix: str = "", suffix: str = "") -> Callable[[ProviderRequest], ScriptedResponse]:
    """Reply with the canonical read-back text from the newest prepare_order_readback result."""

    def respond(request: ProviderRequest) -> ScriptedResponse:
        result = last_tool_result(request, "prepare_order_readback")
        return say(f"{prefix}{result['readback_text']}{suffix}")

    return respond


def say_follow_up(prefix: str = "") -> Callable[[ProviderRequest], ScriptedResponse]:
    """Reply with the explicit confirmation follow-up from the newest record_confirmation_decision result."""

    def respond(request: ProviderRequest) -> ScriptedResponse:
        result = last_tool_result(request, "record_confirmation_decision")
        return say(f"{prefix}{result['follow_up_question']}")

    return respond


@dataclass
class ScriptedProvider:
    """Plays back ``script`` one step per ``complete`` call."""

    script: Iterable[ScriptStep]
    name: str = "scripted"
    model: str | None = "scripted"
    requests: list[dict[str, Any]] = field(default_factory=list)
    simulated: bool = True              # always: shown as SIMULATED wherever it answers

    def __post_init__(self) -> None:
        self._steps = iter(list(self.script))

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        self.requests.append(request.snapshot())
        step = next(self._steps, None)
        if step is None:
            raise ProviderError(ProviderErrorCode.SCRIPT_EXHAUSTED, "the script has no more responses")
        if callable(step) and not isinstance(step, ProviderError):
            try:
                step = step(request)
            except LookupError as exc:
                raise ProviderError(ProviderErrorCode.SCRIPT_EXHAUSTED, "the scripted step found no tool result to "
                                    "answer from: the conversation diverged from the script") from exc
        if isinstance(step, ProviderError):
            raise step
        stop = step.stop_reason or ("tool_use" if any(b.get("type") == "tool_use" for b in step.content)
                                    else "end_turn")
        return ProviderResponse(content=[dict(b) for b in step.content], stop_reason=stop,
                                usage=ProviderUsage(input_tokens=0, output_tokens=0), model=self.model,
                                request_id=f"scripted-{len(self.requests)}", refusal_category=step.refusal_category)

    @property
    def remaining(self) -> int:
        rest = list(self._steps)
        self._steps = iter(rest)
        return len(rest)
