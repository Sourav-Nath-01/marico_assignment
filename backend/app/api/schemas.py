"""Request and response schemas of the HTTP API.

Responses never carry a confirmation token, a credential or raw audio from the
retailer. The only audio in a response is the agent's synthesised reply.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Mode = Literal["SIMULATED", "LIVE"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StartCallRequest(_Strict):
    retailer_id: str = Field(min_length=1, max_length=16, pattern=r"^[A-Za-z0-9_-]+$")
    mode: Mode = "SIMULATED"
    scenario_id: str | None = Field(default=None, max_length=16, pattern=r"^[A-Za-z0-9_-]+$")
    voice_output: bool = True


class TextTurnRequest(_Strict):
    text: str = Field(max_length=2000)


class ErrorBody(BaseModel):
    code: str
    message: str
    retryable: bool = False
    text_fallback: bool = False          # the call is intact; the retailer can continue by text
    details: dict[str, Any] = Field(default_factory=dict)


class ErrorResponse(BaseModel):
    error: ErrorBody


class ProviderInfo(BaseModel):
    role: Literal["llm", "stt", "tts"]
    label: Literal["SIMULATED", "LIVE", "UNAVAILABLE", "OFF"]
    provider: str | None
    model: str | None
    detail: str


class AgentAudio(BaseModel):
    media_type: str
    base64: str
    provider: str
    model: str
    voice: str
    language_code: str
    simulated: bool
    duration_seconds: float | None
    latency_ms: int


class TranscriptionInfo(BaseModel):
    transcript: str                       # the original provider transcript, unchanged
    selected_language: str
    language: str | None
    language_code: str | None
    language_probability: float | None
    confidence: float | None
    confidence_basis: str
    low_confidence: bool
    provider: str
    model: str
    simulated: bool
    latency_ms: int
    request_id: str | None
    audio_seconds: float | None
    audio_bytes: int


class Latency(BaseModel):
    stt_ms: int | None = None
    llm_ms: int | None = None             # time inside model requests (scripted: near zero)
    agent_ms: int | None = None           # the whole orchestrator turn: model + tools + database
    tts_ms: int | None = None
    total_ms: int
    llm_requests: int = 0


class TurnResponse(BaseModel):
    call_id: str
    turn: int
    status: Literal["OK", "NO_SPEECH", "UNSUPPORTED_LANGUAGE"]
    channel: Literal["text", "voice"]
    retailer_text: str
    transcription: TranscriptionInfo | None = None
    agent_text: str
    agent_language: str
    audio: AgentAudio | None = None
    audio_error: ErrorBody | None = None
    notices: list[str] = Field(default_factory=list)
    latency: Latency
    state: dict[str, Any]


class StartCallResponse(BaseModel):
    call_id: str
    blocked: bool
    block_reasons: list[str]
    opening_line: str | None
    audio: AudioOrNone = None
    audio_error: ErrorBody | None = None
    notices: list[str] = Field(default_factory=list)
    state: dict[str, Any]


AudioOrNone = AgentAudio | None
StartCallResponse.model_rebuild()
