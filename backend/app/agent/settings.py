"""Agent settings, from environment variables.

No credential is read here. :func:`credential_source` only says *whether* an
environment credential is present; its value is never read into application
code, printed or logged (the Anthropic SDK reads it itself).

Authentication of this application (the Anthropic SDK inside the agent) is
separate from Claude Code's own login: signing Claude Code in or out does not
configure this application, and this application never uses Claude Code's
session. The SDK (2.18) resolves a credential in this order, first match wins:
``ANTHROPIC_API_KEY``, then ``ANTHROPIC_AUTH_TOKEN``, then the profile named by
``ANTHROPIC_PROFILE``, then workload-identity federation variables, then the
active profile on disk written by ``ant auth login``. An exported
``ANTHROPIC_API_KEY`` therefore overrides the CLI sign-in (the SDK logs a
one-time warning naming the variable, never its value). ``ant auth status`` shows
which credential is active without sending a request or printing a secret.

==================================  =====================  =======================================
Variable                            Default                Meaning
==================================  =====================  =======================================
MARICO_AGENT_MODEL                  claude-opus-5-5        Anthropic model ID
MARICO_AGENT_EFFORT                 low                    output_config.effort (low keeps the
                                                           time to first token short on a call)
MARICO_AGENT_MAX_TOKENS             4096                   per response, thinking included
MARICO_AGENT_TIMEOUT_SECONDS        30                     per HTTP request
MARICO_AGENT_MAX_RETRIES            2                      SDK retries (timeouts, 429, 5xx)
MARICO_AGENT_MAX_TOOL_ROUNDS        8                      model calls per retailer turn
MARICO_AGENT_MAX_TOOLS_PER_RESPONSE 6                      tool calls executed from one response
MARICO_AGENT_REFUSAL_FALLBACKS      0                      1 = opt in to server-side refusal
                                                           fallbacks (beta); off by default
MARICO_AGENT_PROMPT_CACHING         1                      automatic prompt caching
MARICO_AGENT_STATE_NOTES            system_message         or user_text: how per-turn call state is
                                                           sent (mid-conversation system message, or
                                                           a delimited note in the user turn)
MARICO_AGENT_LOW_CONFIDENCE         0.6                    transcript confidence below which order
                                                           changes are blocked for that turn
                                                           (0.3-0.95: the guard can be tuned, not
                                                           switched off)
==================================  =====================  =======================================

Validation. Every value is checked when the settings are built, and an invalid one
raises ``ValueError`` naming the variable. Bounds: model ID ``claude-...`` (lower-case
letters, digits, ``-`` and ``.``); max tokens 1-16000 (the adapter does not stream, and
the SDK refuses long non-streaming requests); timeout 1-120 s; retries 0-5; tool rounds
and tools per response 1-20. An empty variable means the default.

Not configurable on purpose: do-not-call, stock checks, the explicit order confirmation,
the confirmation token and the read-back are rules in code, not thresholds.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Literal

DEFAULT_MODEL = "claude-opus-5-5"
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
MODEL_ID = re.compile(r"^claude-[a-z0-9]+(?:[-.][a-z0-9]+)*$")
LOW_CONFIDENCE_RANGE = (0.3, 0.95)
StateNoteMode = Literal["system_message", "user_text"]


@dataclass(frozen=True)
class AgentSettings:
    model: str = DEFAULT_MODEL
    effort: str = "low"
    max_tokens: int = 4096
    timeout_seconds: float = 30.0
    max_retries: int = 2
    max_tool_rounds: int = 8
    max_tools_per_response: int = 6
    refusal_fallbacks: bool = False    # opt in with MARICO_AGENT_REFUSAL_FALLBACKS=1
    prompt_caching: bool = True
    state_note_mode: StateNoteMode = "system_message"
    low_confidence_threshold: float = 0.6
    max_consecutive_provider_failures: int = 2
    max_utterance_chars: int = 1000

    def __post_init__(self) -> None:
        if not MODEL_ID.match(self.model or ""):
            raise ValueError(f"MARICO_AGENT_MODEL must be an Anthropic model ID such as {DEFAULT_MODEL!r}, "
                             f"got {self.model!r}")
        if self.effort not in EFFORT_LEVELS:
            raise ValueError(f"MARICO_AGENT_EFFORT must be one of {EFFORT_LEVELS}, got {self.effort!r}")
        for name, high in (("max_tokens", 16_000), ("max_tool_rounds", 20), ("max_tools_per_response", 20),
                           ("max_consecutive_provider_failures", 10), ("max_utterance_chars", 10_000)):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= high:
                raise ValueError(f"{name} must be a whole number from 1 to {high}, got {value!r}")
        if isinstance(self.max_retries, bool) or not isinstance(self.max_retries, int) or not 0 <= self.max_retries <= 5:
            raise ValueError(f"max_retries (MARICO_AGENT_MAX_RETRIES) must be 0-5, got {self.max_retries!r}")
        if not 1 <= self.timeout_seconds <= 120:
            raise ValueError(f"timeout_seconds (MARICO_AGENT_TIMEOUT_SECONDS) must be 1-120, got {self.timeout_seconds!r}")
        if self.state_note_mode not in ("system_message", "user_text"):
            raise ValueError(f"MARICO_AGENT_STATE_NOTES must be system_message or user_text, got {self.state_note_mode!r}")
        low, high = LOW_CONFIDENCE_RANGE
        if not low <= self.low_confidence_threshold <= high:
            raise ValueError(f"low_confidence_threshold (MARICO_AGENT_LOW_CONFIDENCE) must be {low}-{high}, "
                             f"got {self.low_confidence_threshold!r}")


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if not value:
        return default
    if not value.isdigit():
        raise ValueError(f"{name} must be a whole number, got {value!r}")
    return int(value)


def _env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    if not value:
        return default
    try:
        return float(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {value!r}") from exc


def _env_flag(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if not value:
        return default
    if value not in ("0", "1"):
        raise ValueError(f"{name} must be 0 or 1, got {value!r}")
    return value == "1"


def get_agent_settings() -> AgentSettings:
    return AgentSettings(
        model=(os.environ.get("MARICO_AGENT_MODEL") or "").strip() or DEFAULT_MODEL,
        effort=(os.environ.get("MARICO_AGENT_EFFORT") or "").strip() or "low",
        max_tokens=_env_int("MARICO_AGENT_MAX_TOKENS", 4096),
        timeout_seconds=_env_float("MARICO_AGENT_TIMEOUT_SECONDS", 30.0),
        max_retries=_env_int("MARICO_AGENT_MAX_RETRIES", 2),
        max_tool_rounds=_env_int("MARICO_AGENT_MAX_TOOL_ROUNDS", 8),
        max_tools_per_response=_env_int("MARICO_AGENT_MAX_TOOLS_PER_RESPONSE", 6),
        refusal_fallbacks=_env_flag("MARICO_AGENT_REFUSAL_FALLBACKS", False),
        prompt_caching=_env_flag("MARICO_AGENT_PROMPT_CACHING", True),
        state_note_mode=os.environ.get("MARICO_AGENT_STATE_NOTES") or "system_message",  # type: ignore[arg-type]
        low_confidence_threshold=_env_float("MARICO_AGENT_LOW_CONFIDENCE", 0.6),
    )


def credential_source() -> str | None:
    """The NAME of the environment credential the SDK will use, or None. Never the value."""
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        if os.environ.get(name, "").strip():
            return name
    return None


SETUP_INSTRUCTIONS = """\
Live LLM mode needs an Anthropic API credential for this application (never printed or logged).
This is separate from Claude Code's own login, which this application does not use.
  1. Sign in with the Anthropic CLI:   ant auth login        (browser sign-in; no key to copy)
     or set an API key in your shell:   export ANTHROPIC_API_KEY=...   (from the Claude Console)
     Check which credential is active:  ant auth status     (sends no request; shows no secret)
     An exported ANTHROPIC_API_KEY takes precedence over the ant auth login sign-in.
  2. Optional: MARICO_AGENT_MODEL (default claude-opus-5-5), MARICO_AGENT_EFFORT (default low),
     MARICO_AGENT_REFUSAL_FALLBACKS=1 to opt in to server-side refusal fallbacks (off by default).
  3. Run:  python -m app.agent.demo --retailer-id R039 --provider anthropic
           python -m app.agent.scenarios --provider anthropic --only CS01
     (--provider auto uses the live API only when ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN is set;
      after ant auth login, pass --provider anthropic explicitly.)
Every live turn is a paid API request. Automated tests never make one."""
