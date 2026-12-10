"""The call manager: the API's only path to the Phase 4 agent and the business engines.

Each call has its own :class:`CallHandle`: its own ``CallAgent`` (session, history,
order, records), its own providers, its own lock and an unguessable call ID. Every
database operation runs on one dedicated worker thread (SQLite connections stay on the
thread that opened them); speech requests run on the request's thread.

Databases
    * SIMULATED calls each run on a private copy of the demo database, taken when the call
      starts and deleted when it ends, so every scripted demo behaves exactly as tested.
    * LIVE calls share the demo database, so orders reserve stock and do-not-call requests
      persist across calls. The demo database is a copy of the working database made at
      startup (``MARICO_API_PERSIST=1`` uses the working database itself).

Raw audio is never written: uploads are read into memory, validated, sent to the
speech-to-text provider and dropped. Nothing in a call record or the state holds audio.
"""

from __future__ import annotations

import base64
import logging
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from app.agent.conversation_state import TERMINAL_STATES
from app.agent.anthropic_provider import anthropic_credential_resolvable
from app.agent.orchestrator import AgentStartupError, CallAgent, CallStart, TurnResult, require_operational_schema
from app.agent.provider import LLMProvider, ProviderRequest, ProviderResponse
from app.agent.scenarios import Scenario
from app.agent.scripted_provider import ScriptedProvider
from app.agent.settings import AgentSettings, credential_source
from app.api.demos import ALL_SCENARIOS_BY_ID
from app.api.settings import ApiSettings
from app.api.state import build_state
from app.config import Settings
from app.data.repository import connect, get_preferences, get_retailer, list_retailers
from app.domain.calls import CallChannel
from app.services.call_records import CallRecords
from app.voice.audio import AudioClip, AudioRejected, validate_audio
from app.voice.scripted import ScriptedSpeechToText, ScriptedTextToSpeech
from app.voice.settings import VoiceSettings, sarvam_key_present
from app.voice.speech import (
    STT_SELECTIONS,
    SpeechAudio,
    SpeechErrorCode,
    SpeechProviderError,
    SpeechToText,
    TextToSpeech,
    Transcription,
    voice_language,
)

log = logging.getLogger(__name__)
T = TypeVar("T")

SIMULATED = "SIMULATED"
LIVE = "LIVE"


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, *, retryable: bool = False,
                 text_fallback: bool = False, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retryable = retryable
        self.text_fallback = text_fallback
        self.details = details or {}

    def body(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message, "retryable": self.retryable,
                          "text_fallback": self.text_fallback, "details": self.details}}


class TimedProvider:
    """Wraps the LLM provider of a call; measures time spent inside model requests.

    ``simulated`` is the wrapped provider's own declaration (the scripted model says True,
    the Anthropic adapter False), so the console labels what actually answers, not the mode.
    """

    def __init__(self, inner: LLMProvider, *, default_simulated: bool) -> None:
        self.inner = inner
        self.name = inner.name
        self.model = inner.model
        self.simulated: bool = getattr(inner, "simulated", default_simulated)
        self.elapsed_ms = 0
        self.requests = 0

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        started = time.perf_counter()
        try:
            return self.inner.complete(request)
        finally:
            self.elapsed_ms += int((time.perf_counter() - started) * 1000)
            self.requests += 1


@dataclass
class TurnEntry:
    turn: int
    channel: str
    status: str
    retailer_text: str
    agent_text: str
    agent_language: str
    transcription: dict[str, Any] | None
    audio: dict[str, Any] | None          # provider metadata only, never the audio itself
    audio_error: dict[str, Any] | None
    notices: list[str]
    latency: dict[str, Any]


@dataclass
class CallHandle:
    call_id: str
    mode: str
    retailer_id: str
    scenario: Scenario | None
    voice_output: bool
    agent: CallAgent | None = None
    conn: sqlite3.Connection | None = None
    private_db: Path | None = None
    llm: TimedProvider | None = None
    stt: SpeechToText | None = None
    tts: TextToSpeech | None = None
    stt_unavailable: str | None = None
    tts_unavailable: str | None = None
    start: CallStart | None = None
    opening_audio: dict[str, Any] | None = None
    script_index: int = 0
    preferred_language: str | None = None
    turns: list[TurnEntry] = field(default_factory=list)
    ended: bool = False
    final_state: dict[str, Any] | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    last_active: float = field(default_factory=time.monotonic)

    def next_script_line(self) -> tuple[str, float | None]:
        assert self.scenario is not None
        if self.script_index >= len(self.scenario.turns):
            raise ApiError(409, "SCRIPT_FINISHED", "the demo script has no more retailer lines; end the call")
        line = self.scenario.turns[self.script_index]
        return line.says, line.confidence


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def percentile(values: list[int], q: float) -> int | None:
    """Nearest-rank percentile."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, int(-(-q * len(ordered) // 1)))     # ceil(q * n)
    return ordered[min(rank, len(ordered)) - 1]


class CallManager:
    def __init__(self, settings: Settings, *, api: ApiSettings | None = None, voice: VoiceSettings | None = None,
                 agent_settings: AgentSettings | None = None,
                 live_llm_factory: Callable[[], LLMProvider] | None = None,
                 live_stt_factory: Callable[[], SpeechToText] | None = None,
                 live_tts_factory: Callable[[], TextToSpeech] | None = None) -> None:
        self.settings = settings
        self.api = api or ApiSettings()
        self.voice = voice or VoiceSettings()
        self.agent_settings = agent_settings or AgentSettings()
        self._live_llm_factory = live_llm_factory
        self._live_stt_factory = live_stt_factory
        self._live_tts_factory = live_tts_factory
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="marico-agent")
        self._calls: dict[str, CallHandle] = {}
        self._lock = threading.Lock()
        self.latencies: list[dict[str, Any]] = []
        self.workdir = Path(tempfile.mkdtemp(prefix="marico-api-"))
        source = Path(settings.database_path)
        if not source.exists():
            raise AgentStartupError(f"database {source} not found; run python -m app.data.loader first")
        if self.api.persist:
            self.demo_db = source
        else:
            self.demo_db = self.workdir / "demo.db"
            self._run(lambda: _copy_database(source, self.demo_db))
        self._run(self._check_schema)

    # ------------------------------------------------------------------ plumbing

    def _run(self, fn: Callable[[], T]) -> T:
        return self._executor.submit(fn).result()

    def _contactable(self, retailer_id: str) -> bool:
        conn = connect(self.demo_db)
        try:
            if get_retailer(conn, retailer_id) is None:
                raise ApiError(404, "RETAILER_NOT_FOUND", f"unknown retailer {retailer_id!r}")
            return CallRecords(conn).contact_status(retailer_id).allowed
        finally:
            conn.close()

    def _check_schema(self) -> None:
        conn = connect(self.demo_db)
        try:
            require_operational_schema(conn)
        finally:
            conn.close()

    def close(self) -> None:
        with self._lock:
            handles = list(self._calls.values())
            self._calls.clear()
        for handle in handles:
            try:
                self._release(handle)
            except Exception:  # noqa: BLE001 - best effort at shutdown
                log.exception("cleanup failed call_id=%s", handle.call_id)
        self._executor.shutdown(wait=True)
        shutil.rmtree(self.workdir, ignore_errors=True)

    def _get(self, call_id: str) -> CallHandle:
        with self._lock:
            handle = self._calls.get(call_id)
        if handle is None:
            raise ApiError(404, "CALL_NOT_FOUND", "no such call (it may have expired)")
        return handle

    # ------------------------------------------------------------------ health and lookups

    def health(self) -> dict[str, Any]:
        llm_ready = self._live_llm_factory is not None or anthropic_credential_resolvable()
        speech_ready = sarvam_key_present()
        return {
            "status": "ok",
            "voice": "turn-based (one recorded utterance per turn); not real-time telephony",
            "modes": {
                "SIMULATED": {"available": True, "llm": "scripted", "stt": "scripted", "tts": "scripted"},
                "LIVE": {"available": self.api.live_enabled, "enabled_by": "MARICO_LIVE_MODE=1",
                         "anthropic_credential_in_environment": credential_source() is not None,
                         "anthropic_credential_resolvable": llm_ready,
                         "sarvam_api_key_configured": speech_ready,
                         # whether each LIVE provider could be used now (nothing is sent to find out)
                         "providers": {
                             "llm": {"ready": llm_ready, "provider": "anthropic", "model": self.agent_settings.model},
                             "stt": {"ready": speech_ready or self._live_stt_factory is not None,
                                     "provider": "sarvam", "model": self.voice.stt_model},
                             "tts": {"ready": speech_ready or self._live_tts_factory is not None,
                                     "provider": "sarvam", "model": self.voice.tts_model}}},
            },
            "voice_limits": {"max_audio_seconds": self.voice.max_audio_seconds,
                             "min_audio_seconds": self.voice.min_audio_seconds,
                             "max_audio_bytes": self.voice.max_audio_bytes},
            "database": {"schema": "v5", "demo_database": "working database" if self.api.persist
                         else "temporary copy of the working database"},
            "active_calls": sum(1 for h in self._calls.values() if not h.ended),
        }

    def retailers(self) -> list[dict[str, Any]]:
        def work() -> list[dict[str, Any]]:
            conn = connect(self.demo_db)
            try:
                records = CallRecords(conn)
                out = []
                for r in list_retailers(conn):
                    status = records.contact_status(r.retailer_id)
                    prefs = get_preferences(conn, r.retailer_id)
                    out.append({
                        "retailer_id": r.retailer_id, "retailer_name": r.retailer_name, "city": r.city,
                        "state": r.state, "preferred_language": r.preferred_language,
                        "distributor_id": r.distributor_id, "outlet_type": r.outlet_type,
                        "segment": r.retailer_segment,
                        "do_not_call": not status.allowed,
                        "do_not_call_sources": [s for s, on in (("workbook flag", status.workbook_do_not_call),
                                                                ("recorded request", bool(status.suppression_id)))
                                                if on],
                        "calling_window": (f"{prefs.calling_window_start:%H:%M}-{prefs.calling_window_end:%H:%M}"
                                           if prefs else None),
                        "voice_language_supported": voice_language(r.preferred_language) is not None,
                    })
                return out
            finally:
                conn.close()
        return self._run(work)

    # ------------------------------------------------------------------ start

    def start_call(self, retailer_id: str, mode: str, scenario_id: str | None, voice_output: bool) -> dict[str, Any]:
        self._evict_idle()
        with self._lock:
            active = sum(1 for h in self._calls.values() if not h.ended)
        if active >= self.api.max_active_calls:
            raise ApiError(429, "TOO_MANY_CALLS", "too many calls are in progress; end one first", retryable=True)
        scenario = None
        if mode == SIMULATED:
            if scenario_id is None:
                # Without a script only the do-not-call block can be shown (it happens before any conversation).
                if self._run(lambda: self._contactable(retailer_id)):
                    raise ApiError(422, "SCENARIO_REQUIRED", "SIMULATED calls follow a demo script; choose a "
                                                             "scenario for this retailer (or use a LIVE call)")
                scenario = Scenario("BLOCK", "Do-not-call check", retailer_id, "", (), (), ())
            else:
                scenario = ALL_SCENARIOS_BY_ID.get(scenario_id)
            if scenario is None:
                raise ApiError(404, "SCENARIO_NOT_FOUND", f"no demo scenario {scenario_id!r}")
            if scenario.retailer_id != retailer_id:
                raise ApiError(422, "SCENARIO_RETAILER_MISMATCH",
                               f"scenario {scenario_id} is scripted for retailer {scenario.retailer_id}")
        else:
            if not self.api.live_enabled:
                raise ApiError(403, "LIVE_MODE_DISABLED", "LIVE mode is off; set MARICO_LIVE_MODE=1 and provider "
                                                          "credentials, then restart the server")
            if scenario_id is not None:
                raise ApiError(422, "SCENARIO_NOT_ALLOWED", "LIVE calls are unscripted; do not pass a scenario")

        handle = CallHandle(call_id="", mode=mode, retailer_id=retailer_id, scenario=scenario,
                            voice_output=voice_output)
        self._configure_providers(handle)

        def work() -> CallStart:
            if mode == SIMULATED:
                handle.private_db = self.workdir / f"call-{uuid.uuid4().hex}.db"
                _copy_database(self.demo_db, handle.private_db)
                handle.conn = connect(handle.private_db)
            else:
                handle.conn = connect(self.demo_db)
            retailer = get_retailer(handle.conn, retailer_id)
            if retailer is None:
                raise ApiError(404, "RETAILER_NOT_FOUND", f"unknown retailer {retailer_id!r}")
            handle.preferred_language = retailer.preferred_language
            assert handle.llm is not None
            handle.agent = CallAgent(handle.conn, self.settings, handle.llm, agent_settings=self.agent_settings,
                                     channel=CallChannel.VOICE if handle.stt is not None else
                                     CallChannel.TEXT_SIMULATION)
            return handle.agent.start_call(retailer_id)

        try:
            start = self._run(work)
        except Exception:
            self._run(lambda: self._close_db(handle))
            raise
        handle.call_id = start.call_id
        handle.start = start
        with self._lock:
            self._calls[handle.call_id] = handle
        audio = audio_error = None
        notices: list[str] = []
        if start.blocked:
            log.info("api call blocked before any provider request call_id=%s retailer=%s", start.call_id,
                     retailer_id)
            self._finish(handle)
        elif start.opening_line and handle.tts is not None:
            audio, audio_error, _ = self._synthesize(handle, start.opening_line, start.language or "English")
            handle.opening_audio = audio and {k: v for k, v in audio.items() if k != "base64"}
        preferred = handle.preferred_language
        if not start.blocked and (handle.stt or handle.tts) and preferred and voice_language(preferred) is None:
            notices.append(f"{preferred} is this retailer's preferred language, but voice is verified for Hindi, "
                           f"English and Hinglish only. If the conversation continues in {preferred}, {preferred} "
                           f"speech is not transcribed and replies are shown as text without audio; the retailer "
                           f"can continue in Hindi or English, or ask for a callback.")
        return {"call_id": start.call_id, "blocked": start.blocked, "block_reasons": list(start.block_reasons),
                "opening_line": start.opening_line, "audio": audio, "audio_error": audio_error,
                "notices": notices, "state": self.state(start.call_id)}

    def _configure_providers(self, handle: CallHandle) -> None:
        if handle.mode == SIMULATED:
            assert handle.scenario is not None
            handle.llm = TimedProvider(ScriptedProvider(handle.scenario.script()), default_simulated=True)
            handle.stt = ScriptedSpeechToText(handle.next_script_line)
            handle.tts = ScriptedTextToSpeech() if handle.voice_output else None
            if not handle.voice_output:
                handle.tts_unavailable = "voice output switched off for this call"
            return
        if self._live_llm_factory is not None:
            llm = self._live_llm_factory()
        else:
            from app.agent.anthropic_provider import AnthropicProvider
            llm = AnthropicProvider(self.agent_settings)
        has_credential = getattr(llm, "credential_available", None)
        if callable(has_credential) and not has_credential():
            # Fail before the call starts: a LIVE call without a model would only fail on its first turn.
            details: dict[str, Any] = {"fallback_mode": SIMULATED}
            if getattr(llm, "configuration_problem", None):
                details["problem"] = llm.configuration_problem
            raise ApiError(503, "LLM_NOT_CONFIGURED",
                           "LIVE calls need an Anthropic credential for this application, and none was found. "
                           "Set ANTHROPIC_API_KEY (or run `ant auth login`) and restart the API. "
                           "Simulated demo calls work without one.", details=details)
        handle.llm = TimedProvider(llm, default_simulated=False)
        self._configure_live_speech(handle)
        for role, provider in (("speech-to-text", handle.stt), ("text-to-speech", handle.tts)):
            if provider is not None and provider.simulated:
                # Never let a scripted transcript or a chime pass as a LIVE provider result.
                _close_providers(handle)
                raise ApiError(500, "SIMULATED_PROVIDER_IN_LIVE_MODE",
                               f"a simulated {role} provider was configured for a LIVE call; refusing to start")

    def _configure_live_speech(self, handle: CallHandle) -> None:
        if self._live_stt_factory is not None:
            handle.stt = self._live_stt_factory()
        elif sarvam_key_present():
            from app.voice.sarvam import SarvamSpeechToText
            handle.stt = SarvamSpeechToText(self.voice)
        else:
            handle.stt_unavailable = "SARVAM_API_KEY is not set: voice input is off; use text"
        if not handle.voice_output:
            handle.tts_unavailable = "voice output switched off for this call"
        elif self._live_tts_factory is not None:
            handle.tts = self._live_tts_factory()
        elif sarvam_key_present():
            from app.voice.sarvam import SarvamTextToSpeech
            handle.tts = SarvamTextToSpeech(self.voice)
        else:
            handle.tts_unavailable = "SARVAM_API_KEY is not set: replies are text only"

    # ------------------------------------------------------------------ turns

    def text_turn(self, call_id: str, text: str) -> dict[str, Any]:
        handle = self._get(call_id)
        if not handle.lock.acquire(blocking=False):
            raise ApiError(409, "TURN_IN_PROGRESS", "this call is still processing the previous turn", retryable=True)
        try:
            started = time.perf_counter()
            self._require_open(handle)
            confidence = None
            if handle.mode == SIMULATED:
                expected, confidence = handle.next_script_line()
                if _normalise(text) != _normalise(expected):
                    raise ApiError(409, "SCRIPT_MISMATCH", "SIMULATED calls follow the demo script: the scripted "
                                   "model would answer the script, not these words. Send the next scripted line, "
                                   "or use a LIVE call for free conversation.", details={"expected": expected})
            return self._converse(handle, "text", text, confidence, None, started, stt_ms=None)
        finally:
            handle.lock.release()

    def audio_turn(self, call_id: str, data: bytes, content_type: str | None, language: str | None) -> dict[str, Any]:
        handle = self._get(call_id)
        if not handle.lock.acquire(blocking=False):
            raise ApiError(409, "TURN_IN_PROGRESS", "this call is still processing the previous turn", retryable=True)
        try:
            started = time.perf_counter()
            self._require_open(handle)
            if handle.stt is None:
                raise ApiError(409, "VOICE_INPUT_UNAVAILABLE", handle.stt_unavailable or "voice input is off",
                               text_fallback=True)
            selected = language or self._call_language(handle)
            if selected not in STT_SELECTIONS:
                raise ApiError(422, "UNSUPPORTED_SPEECH_LANGUAGE",
                               f"speech recognition is offered for Hindi, English, Hinglish or Auto (Hindi/English "
                               f"detection), not {selected!r}", text_fallback=True,
                               details={"supported": list(STT_SELECTIONS)})
            try:
                clip = validate_audio(data, content_type, self.voice)
            except AudioRejected as exc:
                raise ApiError(exc.http_status, exc.code, exc.message, text_fallback=True) from None
            finally:
                data = b""                                  # drop our reference to the raw upload
            audio_meta = {"audio_seconds": clip.duration_seconds, "audio_bytes": len(clip.data)}
            if clip.silent:
                clip = AudioClip()
                return self._no_speech(handle, started, audio_meta, None)
            stt_started = time.perf_counter()
            try:
                transcription = handle.stt.transcribe(clip, selected)
            except SpeechProviderError as exc:
                raise ApiError(_speech_status(exc), f"STT_{exc.code.value}", exc.message,
                               retryable=exc.retryable, text_fallback=True,
                               details={"provider": exc.provider, "attempts": exc.attempts}) from None
            finally:
                clip = AudioClip()                          # the recording is not kept anywhere
            stt_ms = int((time.perf_counter() - stt_started) * 1000)
            info = self._transcription_info(transcription, audio_meta, stt_ms)
            if transcription.unsupported_language:
                return self._unsupported_language(handle, transcription, info, started, stt_ms)
            if not transcription.simulated and not transcription.transcript.strip():
                return self._no_speech(handle, started, audio_meta, info)
            return self._converse(handle, "voice", transcription.transcript, transcription.confidence, info, started,
                                  stt_ms=stt_ms)
        finally:
            handle.lock.release()

    def _converse(self, handle: CallHandle, channel: str, text: str, confidence: float | None,
                  info: dict[str, Any] | None, started: float, *, stt_ms: int | None) -> dict[str, Any]:
        assert handle.agent is not None and handle.llm is not None
        llm_before, requests_before = handle.llm.elapsed_ms, handle.llm.requests
        agent_started = time.perf_counter()
        result: TurnResult = self._run(lambda: handle.agent.handle_turn(text, transcript_confidence=confidence))
        agent_ms = int((time.perf_counter() - agent_started) * 1000)
        if handle.mode == SIMULATED:
            handle.script_index += 1
        notices = []
        threshold = self.agent_settings.low_confidence_threshold
        if confidence is not None and confidence < threshold:
            notices.append(f"Low transcript confidence ({confidence:.2f} < {threshold:.2f}): order changes were "
                           f"blocked for this turn and the agent asked again.")
        if result.provider_error:
            notices.append(f"The language model failed this turn ({result.provider_error}); nothing was changed.")
        audio = audio_error = None
        tts_ms = None
        if result.reply.strip() and handle.tts is not None:
            audio, audio_error, tts_ms = self._synthesize(handle, result.reply, result.language)
        elif handle.tts is None and handle.tts_unavailable:
            notices.append(f"Voice output: {handle.tts_unavailable}.")
        latency = {"stt_ms": stt_ms, "llm_ms": handle.llm.elapsed_ms - llm_before, "agent_ms": agent_ms,
                   "tts_ms": tts_ms, "total_ms": int((time.perf_counter() - started) * 1000),
                   "llm_requests": handle.llm.requests - requests_before}
        self._record_latency(handle, channel, latency)
        entry = TurnEntry(turn=len(handle.turns) + 1, channel=channel, status="OK", retailer_text=text,
                          agent_text=result.reply, agent_language=result.language, transcription=info,
                          audio=audio and {k: v for k, v in audio.items() if k != "base64"}, audio_error=audio_error,
                          notices=notices, latency=latency)
        handle.turns.append(entry)
        handle.last_active = time.monotonic()
        if result.ended or self._run(lambda: handle.agent.session is not None
                                     and handle.agent.session.state in TERMINAL_STATES):
            self._finish(handle)
        return self._turn_response(handle, entry, audio)

    def _no_speech(self, handle: CallHandle, started: float, audio_meta: dict[str, Any],
                   info: dict[str, Any] | None) -> dict[str, Any]:
        language = self._call_language(handle)
        text = NO_SPEECH.get(language, NO_SPEECH["English"])
        latency = {"stt_ms": info["latency_ms"] if info else None, "llm_ms": 0, "agent_ms": 0, "tts_ms": None,
                   "total_ms": int((time.perf_counter() - started) * 1000), "llm_requests": 0}
        entry = TurnEntry(turn=len(handle.turns) + 1, channel="voice", status="NO_SPEECH", retailer_text="",
                          agent_text=text, agent_language=language, transcription=info, audio=None, audio_error=None,
                          notices=["Nothing was heard in the recording; the conversation was not changed."],
                          latency=latency)
        handle.turns.append(entry)
        return self._turn_response(handle, entry, None)

    def _unsupported_language(self, handle: CallHandle, transcription: Transcription, info: dict[str, Any],
                              started: float, stt_ms: int) -> dict[str, Any]:
        from app.voice.speech import SARVAM_LANGUAGE_NAMES
        detected = SARVAM_LANGUAGE_NAMES.get(transcription.language_code or "", transcription.language_code)
        language = self._call_language(handle)
        text = UNSUPPORTED.get(language, UNSUPPORTED["English"]).format(language=detected)
        latency = {"stt_ms": stt_ms, "llm_ms": 0, "agent_ms": 0, "tts_ms": None,
                   "total_ms": int((time.perf_counter() - started) * 1000), "llm_requests": 0}
        entry = TurnEntry(turn=len(handle.turns) + 1, channel="voice", status="UNSUPPORTED_LANGUAGE",
                          retailer_text=transcription.transcript, agent_text=text, agent_language=language,
                          transcription=info, audio=None, audio_error=None,
                          notices=[f"Speech was detected as {detected}, which has no verified voice support. It was "
                                   f"not passed to the agent. Continue in Hindi, English or Hinglish, or ask for a "
                                   f"person (callback)."], latency=latency)
        handle.turns.append(entry)
        return self._turn_response(handle, entry, None)

    def _synthesize(self, handle: CallHandle, text: str,
                    language: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None, int | None]:
        assert handle.tts is not None
        started = time.perf_counter()
        try:
            speech: SpeechAudio = handle.tts.synthesize(text, language)
        except SpeechProviderError as exc:
            took = int((time.perf_counter() - started) * 1000)
            hint = (" The retailer can continue in Hindi, English or Hinglish, or ask for a colleague to call back."
                    if exc.code is SpeechErrorCode.UNSUPPORTED_LANGUAGE else "")
            return None, {"code": f"TTS_{exc.code.value}", "message": exc.message + hint, "retryable": exc.retryable,
                          "text_fallback": True, "details": {"provider": exc.provider}}, took
        took = int((time.perf_counter() - started) * 1000)
        return {"media_type": speech.media_type, "base64": base64.b64encode(speech.data).decode("ascii"),
                "provider": speech.provider, "model": speech.model, "voice": speech.voice,
                "language_code": speech.language_code, "simulated": speech.simulated,
                "duration_seconds": speech.duration_seconds, "latency_ms": took}, None, took

    def _transcription_info(self, t: Transcription, audio_meta: dict[str, Any], stt_ms: int) -> dict[str, Any]:
        threshold = self.agent_settings.low_confidence_threshold
        return {"transcript": t.transcript, "selected_language": t.selected_language, "language": t.language,
                "language_code": t.language_code, "language_probability": t.language_probability,
                "confidence": t.confidence, "confidence_basis": t.confidence_basis,
                "low_confidence": t.confidence is not None and t.confidence < threshold, "provider": t.provider,
                "model": t.model, "simulated": t.simulated, "latency_ms": t.latency_ms or stt_ms,
                "request_id": t.request_id, **audio_meta}

    def _turn_response(self, handle: CallHandle, entry: TurnEntry, audio: dict[str, Any] | None) -> dict[str, Any]:
        return {"call_id": handle.call_id, "turn": entry.turn, "status": entry.status, "channel": entry.channel,
                "retailer_text": entry.retailer_text, "transcription": entry.transcription,
                "agent_text": entry.agent_text, "agent_language": entry.agent_language, "audio": audio,
                "audio_error": entry.audio_error, "notices": entry.notices, "latency": entry.latency,
                "state": self.state(handle.call_id)}

    def _record_latency(self, handle: CallHandle, channel: str, latency: dict[str, Any]) -> None:
        with self._lock:
            self.latencies.append({"mode": handle.mode, "channel": channel, **latency})
            del self.latencies[:-2000]

    def _call_language(self, handle: CallHandle) -> str:
        if handle.agent is not None and handle.agent.session is not None:
            return handle.agent.session.current_language
        return (handle.start.language if handle.start and handle.start.language else "English")

    @staticmethod
    def _require_open(handle: CallHandle) -> None:
        if handle.start is not None and handle.start.blocked:
            raise ApiError(409, "CALL_BLOCKED", "this retailer must not be called; the call was blocked")
        if handle.ended:
            raise ApiError(409, "CALL_ENDED", "this call has ended")

    # ------------------------------------------------------------------ end, state, cleanup

    def end_call(self, call_id: str) -> dict[str, Any]:
        handle = self._get(call_id)
        with handle.lock:
            if not handle.ended:
                self._finish(handle)
        return self.state(call_id)

    def _finish(self, handle: CallHandle) -> None:
        """End the call (if the agent has not), take the final state, release the database."""
        def work() -> dict[str, Any]:
            agent = handle.agent
            if agent is not None and agent.session is not None:
                if agent.records.call_summary(handle.call_id).status == "IN_PROGRESS":
                    agent.end_call()
            handle.ended = True
            snapshot = build_state(handle)
            self._close_db(handle)
            return snapshot
        handle.final_state = self._run(work)
        handle.agent = None
        _close_providers(handle)

    def _close_db(self, handle: CallHandle) -> None:
        if handle.conn is not None:
            handle.conn.close()
            handle.conn = None
        if handle.private_db is not None:
            for suffix in ("", "-wal", "-shm", "-journal"):
                Path(f"{handle.private_db}{suffix}").unlink(missing_ok=True)
            handle.private_db = None

    def _release(self, handle: CallHandle) -> None:
        if not handle.ended:
            self._finish(handle)

    def state(self, call_id: str) -> dict[str, Any]:
        handle = self._get(call_id)
        if handle.final_state is not None:
            return handle.final_state
        return self._run(lambda: build_state(handle))

    def _evict_idle(self) -> None:
        now = time.monotonic()
        with self._lock:
            stale = [h for h in self._calls.values() if now - h.last_active > self.api.idle_timeout_seconds]
        for handle in stale:
            with handle.lock:
                self._release(handle)
            with self._lock:
                self._calls.pop(handle.call_id, None)

    def latency_summary(self) -> dict[str, Any]:
        with self._lock:
            rows = list(self.latencies)
        out: dict[str, Any] = {}
        for mode in (SIMULATED, LIVE):
            selected = [r for r in rows if r["mode"] == mode]
            stages = {}
            for stage in ("stt_ms", "llm_ms", "agent_ms", "tts_ms", "total_ms"):
                values = [r[stage] for r in selected if r.get(stage) is not None]
                stages[stage] = {"n": len(values), "p50": percentile(values, 0.5),
                                 "p95": percentile(values, 0.95) if len(values) >= 20 else None}
            out[mode] = {"turns": len(selected), "stages": stages}
        out["note"] = ("SIMULATED timings measure the backend with scripted providers (no network); they are not "
                       "provider latencies. p95 is reported from 20 measurements.")
        return out


NO_SPEECH = {
    "English": "Sorry, I could not hear anything. Please press the microphone button and speak again.",
    "Hindi": "माफ़ कीजिए, मुझे कुछ सुनाई नहीं दिया। कृपया माइक्रोफ़ोन बटन दबाकर दोबारा बोलिए।",
    "Hinglish": "Maaf kijiye, mujhe kuch sunai nahi diya. Microphone button dabakar dobara boliye.",
}
UNSUPPORTED = {
    "English": "I'm sorry, I can't continue in {language} yet. We can continue in Hindi, English or Hinglish, or I "
               "can ask a colleague to call you back.",
    "Hindi": "माफ़ कीजिए, अभी मैं {language} में बात नहीं कर सकता। हम हिंदी, अंग्रेज़ी या हिंग्लिश में बात कर सकते हैं, या मैं "
             "किसी सहकर्मी से आपको वापस कॉल करवा सकता हूँ।",
    "Hinglish": "Maaf kijiye, abhi main {language} mein baat nahi kar sakta. Hum Hindi, English ya Hinglish mein baat "
                "kar sakte hain, ya main kisi colleague se aapko call back karwa sakta hoon.",
}


def _close_providers(handle: CallHandle) -> None:
    """Release the HTTP connection pools of the live speech adapters (best effort)."""
    for provider in (handle.stt, handle.tts):
        close = getattr(provider, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001 - closing must not fail the call's end
                log.warning("provider close failed call_id=%s", handle.call_id)


def _speech_status(exc: SpeechProviderError) -> int:
    if exc.code is SpeechErrorCode.TIMEOUT:
        return 504
    if exc.code in (SpeechErrorCode.NOT_CONFIGURED, SpeechErrorCode.RATE_LIMITED):
        return 503
    if exc.code is SpeechErrorCode.UNSUPPORTED_LANGUAGE:
        return 422
    return 502


def _copy_database(source: Path, target: Path) -> None:
    """A consistent copy (SQLite backup API) - the source is opened read-only."""
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
