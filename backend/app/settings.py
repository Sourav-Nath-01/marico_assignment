"""Central configuration: every setting the application reads, validated together.

The settings are grouped by concern; each group keeps its own table of variables, defaults
and bounds next to the code that uses it:

==========================  ========================================  =======================================
Group                       Module                                    Variables
==========================  ========================================  =======================================
data and orders             ``app.config.Settings``                   ``MARICO_WORKBOOK_PATH`` ... TTLs
language model              ``app.agent.settings.AgentSettings``      ``MARICO_AGENT_*``
speech and recording        ``app.voice.settings.VoiceSettings``      ``SARVAM_*``, ``MARICO_VOICE_*``
demo API                    ``app.api.settings.ApiSettings``          ``MARICO_API_*``, ``MARICO_LIVE_MODE``
==========================  ========================================  =======================================

:func:`load_settings` builds all four and reports every invalid value at once, so a bad
``.env`` fails at startup with a list of what to fix instead of a traceback on the first
call. An empty variable always means the documented default.

Credentials are not settings. ``ANTHROPIC_API_KEY`` / ``ANTHROPIC_AUTH_TOKEN`` (or an
``ant auth login`` profile) are read by the Anthropic SDK and ``SARVAM_API_KEY`` by the
Sarvam client, when a request is built; this module only reports whether one is present.

Check the environment without starting anything (from ``backend/``)::

    python -m app.settings
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass, fields
from typing import Any, TypeVar

from app.agent.anthropic_provider import anthropic_credential_resolvable
from app.agent.settings import AgentSettings, credential_source, get_agent_settings
from app.api.settings import ApiSettings
from app.config import Settings, get_settings
from app.voice.settings import VoiceSettings, sarvam_key_present

T = TypeVar("T")

SECRET_VARIABLES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "SARVAM_API_KEY")

# Every non-secret variable the backend reads (the .env.example test checks this list against the code).
VARIABLES = (
    "MARICO_WORKBOOK_PATH", "MARICO_DATABASE_PATH", "MARICO_DOCS_DIR", "MARICO_SNAPSHOT_DATE", "MARICO_BUSINESS_DATE",
    "MARICO_CONFIRMATION_TTL_SECONDS", "MARICO_DRAFT_ORDER_TTL_SECONDS",
    "MARICO_AGENT_MODEL", "MARICO_AGENT_EFFORT", "MARICO_AGENT_MAX_TOKENS", "MARICO_AGENT_TIMEOUT_SECONDS",
    "MARICO_AGENT_MAX_RETRIES", "MARICO_AGENT_MAX_TOOL_ROUNDS", "MARICO_AGENT_MAX_TOOLS_PER_RESPONSE",
    "MARICO_AGENT_REFUSAL_FALLBACKS", "MARICO_AGENT_PROMPT_CACHING", "MARICO_AGENT_STATE_NOTES",
    "MARICO_AGENT_LOW_CONFIDENCE",
    "SARVAM_BASE_URL", "SARVAM_STT_MODEL", "SARVAM_TTS_MODEL", "SARVAM_TTS_SPEAKER", "SARVAM_TTS_SAMPLE_RATE",
    "SARVAM_TTS_PACE", "SARVAM_TTS_PREPROCESSING", "SARVAM_HINGLISH_TTS_LANGUAGE", "SARVAM_TIMEOUT_SECONDS",
    "SARVAM_CONNECT_TIMEOUT_SECONDS", "SARVAM_MAX_RETRIES",
    "MARICO_VOICE_MAX_AUDIO_BYTES", "MARICO_VOICE_MAX_AUDIO_SECONDS", "MARICO_VOICE_MIN_AUDIO_SECONDS",
    "MARICO_VOICE_SILENCE_RMS",
    "MARICO_API_HOST", "MARICO_API_PORT", "MARICO_API_CORS_ORIGINS", "MARICO_LIVE_MODE", "MARICO_API_PERSIST",
    "MARICO_API_MAX_ACTIVE_CALLS", "MARICO_API_IDLE_TIMEOUT_SECONDS",
)


class ConfigurationError(ValueError):
    """One or more settings are invalid. ``problems`` names each variable; no value is secret."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = tuple(problems)
        super().__init__("invalid configuration:\n" + "\n".join(f"  - {p}" for p in self.problems))


@dataclass(frozen=True)
class AppSettings:
    data: Settings
    agent: AgentSettings
    voice: VoiceSettings
    api: ApiSettings


def load_settings() -> AppSettings:
    """All settings from the environment, or :class:`ConfigurationError` listing every problem."""
    problems: list[str] = []

    def attempt(build: Callable[[], T]) -> T | None:
        try:
            return build()
        except ValueError as exc:
            problems.append(str(exc))
            return None

    data = attempt(get_settings)
    agent = attempt(get_agent_settings)
    voice = attempt(VoiceSettings.from_env)
    api = attempt(ApiSettings.from_env)
    if problems:
        raise ConfigurationError(problems)
    assert data is not None and agent is not None and voice is not None and api is not None
    return AppSettings(data=data, agent=agent, voice=voice, api=api)


def provider_readiness() -> dict[str, Any]:
    """Which LIVE providers could be used now. Names only, never values; nothing is sent."""
    source = credential_source()
    resolvable = anthropic_credential_resolvable()
    return {
        "anthropic_credential": source or ("SDK profile (ant auth login)" if resolvable else None),
        "sarvam_api_key": sarvam_key_present(),
    }


def describe(settings: AppSettings) -> list[str]:
    """The effective settings as ``group.name = value`` lines. They hold no credential."""
    lines = []
    for group in ("data", "agent", "voice", "api"):
        value = getattr(settings, group)
        for f in fields(value):
            lines.append(f"{group}.{f.name} = {getattr(value, f.name)!r}")
    return lines


def main(argv: list[str] | None = None) -> int:
    del argv
    try:
        settings = load_settings()
    except ConfigurationError as exc:
        print("Configuration is not valid; fix these and retry:\n"
              + "\n".join(f"  - {p}" for p in exc.problems), file=sys.stderr)
        return 2
    print("Effective settings (empty variables use the defaults):")
    for line in describe(settings):
        print(f"  {line}")
    ready = provider_readiness()
    print("LIVE providers (presence only; no request is sent and no value is shown):")
    print(f"  Anthropic credential: {ready['anthropic_credential'] or 'none found'}")
    print(f"  SARVAM_API_KEY: {'set' if ready['sarvam_api_key'] else 'not set'}")
    print(f"  LIVE calls offered: {'yes' if settings.api.live_enabled else 'no (MARICO_LIVE_MODE=0)'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
