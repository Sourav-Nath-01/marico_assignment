"""Sarvam AI speech adapters: Saaras speech-to-text and Bulbul text-to-speech (REST).

Built from the official documentation (read 2026-12-08):

* ``POST https://api.sarvam.ai/speech-to-text`` - ``multipart/form-data`` with ``file``,
  ``model`` (``saaras:v4``), ``mode`` (``transcribe`` | ``translit`` | ...) and
  ``language_code`` (BCP-47, or ``unknown`` to auto-detect). Response: ``request_id``,
  ``transcript``, ``language_code``, ``language_probability`` (auto-detect only). REST
  accepts at most 30 s of audio. No transcript confidence is returned.
* ``POST https://api.sarvam.ai/text-to-speech`` - JSON with ``text`` (at most 2,500
  characters), ``language_code``, ``model`` (``bulbul:v3``), ``speaker``, ``pace``,
  ``speech_sample_rate``, ``output_audio_codec`` (``wav``), ``enable_preprocessing``.
  Response: ``request_id`` and ``audios`` (a list of base64 strings; WAV by default).
* Authentication: header ``api-subscription-key``. Errors:
  ``{"error": {"message", "code", "request_id"}}``; 400 / 422 invalid request,
  403 key, 429 rate or quota, 5xx server.

The key is read from ``SARVAM_API_KEY`` when a request is built and is only ever placed
in that header: it is never logged, never put in an exception message and never
returned. Logs carry the request ID, status, latency, attempts and sizes - never the
transcript, the reply text or the audio.
"""

from __future__ import annotations

import base64
import binascii
import logging
import os
import re
import time
from collections.abc import Callable
from typing import Any

import httpx

from app.voice.audio import AudioClip, concatenate_wavs, wav_duration
from app.voice.settings import VoiceSettings
from app.voice.speech import (
    AUTO,
    AUTO_DETECT_SUPPORTED,
    SpeechAudio,
    SpeechErrorCode,
    SpeechProviderError,
    Transcription,
    derive_confidence,
    voice_language,
)

log = logging.getLogger(__name__)

STT_PATH = "/speech-to-text"
TTS_PATH = "/text-to-speech"


class SarvamClient:
    """A small HTTP client: authentication header, timeouts, retries with backoff, error mapping."""

    def __init__(self, settings: VoiceSettings, *, transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._settings = settings
        self._sleep = sleep
        self._clock = clock
        self._http = httpx.Client(
            base_url=settings.sarvam_base_url, transport=transport,
            timeout=httpx.Timeout(settings.timeout_seconds, connect=settings.connect_timeout_seconds))

    def __repr__(self) -> str:
        return f"SarvamClient(base_url={self._settings.sarvam_base_url!r})"

    def close(self) -> None:
        self._http.close()

    def post(self, path: str, *, provider: str, json: dict[str, Any] | None = None,
             data: dict[str, str] | None = None,
             files: dict[str, tuple[str, bytes, str]] | None = None) -> tuple[dict[str, Any], str | None, int, int]:
        """(body, request_id, attempts, latency_ms) of a successful call, or :class:`SpeechProviderError`."""
        key = os.environ.get("SARVAM_API_KEY", "").strip()
        if not key:
            raise SpeechProviderError(SpeechErrorCode.NOT_CONFIGURED,
                                      "SARVAM_API_KEY is not set, so live speech is unavailable", provider=provider)
        started = self._clock()
        attempts = 0
        while True:
            attempts += 1
            error: SpeechProviderError
            try:
                response = self._http.post(path, headers={"api-subscription-key": key}, json=json, data=data,
                                           files=files)
            except httpx.TimeoutException:
                error = SpeechProviderError(
                    SpeechErrorCode.TIMEOUT, f"{provider} did not answer within {self._settings.timeout_seconds:g} s",
                    provider=provider)
            except httpx.TransportError as exc:
                error = SpeechProviderError(SpeechErrorCode.CONNECTION,
                                            f"could not reach {provider} ({type(exc).__name__})", provider=provider)
            else:
                latency_ms = int((self._clock() - started) * 1000)
                if 200 <= response.status_code < 300:
                    try:
                        body = response.json()
                    except ValueError:
                        body = None
                    if not isinstance(body, dict):
                        raise SpeechProviderError(SpeechErrorCode.MALFORMED_RESPONSE,
                                                  f"{provider} returned a response that is not a JSON object",
                                                  provider=provider, status=response.status_code, attempts=attempts)
                    request_id = body.get("request_id") if isinstance(body.get("request_id"), str) else None
                    log.info("speech provider=%s path=%s status=%d request_id=%s attempts=%d latency_ms=%d",
                             provider, path, response.status_code, request_id, attempts, latency_ms)
                    return body, request_id, attempts, latency_ms
                error = _http_error(response, provider, key)
            error.attempts = attempts
            log.warning("speech provider=%s path=%s error=%s status=%s request_id=%s attempt=%d", provider, path,
                        error.code.value, error.status, error.request_id, attempts)
            if error.retryable and attempts <= self._settings.max_retries:
                self._sleep(self._settings.retry_backoff_seconds * (2 ** (attempts - 1)))
                continue
            raise error


def _http_error(response: httpx.Response, provider: str, key: str) -> SpeechProviderError:
    status = response.status_code
    message, request_id = "", None
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        detail = body.get("error")
        if isinstance(detail, dict):
            message = str(detail.get("message") or "")
            request_id = detail.get("request_id") if isinstance(detail.get("request_id"), str) else None
        elif "detail" in body:
            message = str(body["detail"])
    message = message.replace(key, "[redacted]")[:300] if message else f"HTTP {status}"
    if status in (401, 403):
        code = SpeechErrorCode.AUTHENTICATION
        message = "the Sarvam API key was rejected (check SARVAM_API_KEY)"
    elif status == 429:
        code = SpeechErrorCode.RATE_LIMITED
    elif status >= 500:
        code = SpeechErrorCode.SERVER_ERROR
    else:
        code = SpeechErrorCode.BAD_REQUEST
    return SpeechProviderError(code, f"{provider}: {message}", provider=provider, status=status,
                               request_id=request_id)


class SarvamSpeechToText:
    """Saaras speech-to-text (REST, at most 30 s per utterance)."""

    name = "sarvam"
    simulated = False

    def __init__(self, settings: VoiceSettings, client: SarvamClient | None = None) -> None:
        self._settings = settings
        self._client = client or SarvamClient(settings)
        self.model = settings.stt_model

    def close(self) -> None:
        self._client.close()

    def transcribe(self, clip: AudioClip, selected_language: str) -> Transcription:
        auto = selected_language == AUTO
        if auto:
            language_code, mode = "unknown", "transcribe"
        else:
            language = voice_language(selected_language)
            if language is None:
                raise SpeechProviderError(SpeechErrorCode.UNSUPPORTED_LANGUAGE,
                                          f"speech recognition for {selected_language} is not supported here; "
                                          f"choose Hindi, English or Hinglish", provider="Sarvam speech-to-text")
            language_code, mode = language.stt_language_code, language.stt_mode
        body, request_id, attempts, latency_ms = self._client.post(
            STT_PATH, provider="Sarvam speech-to-text",
            data={"model": self.model, "mode": mode, "language_code": language_code},
            files={"file": (clip.filename, clip.data, clip.content_type)})
        transcript = body.get("transcript")
        if not isinstance(transcript, str):
            raise SpeechProviderError(SpeechErrorCode.MALFORMED_RESPONSE, "the transcript is missing",
                                      provider="Sarvam speech-to-text", request_id=request_id, attempts=attempts)
        detected = body.get("language_code") if isinstance(body.get("language_code"), str) else None
        probability = body.get("language_probability")
        if not isinstance(probability, int | float) or isinstance(probability, bool) or not 0 <= probability <= 1:
            probability = None
        if auto:
            mapped = AUTO_DETECT_SUPPORTED.get(detected) if detected else None
        else:
            mapped = selected_language
        confidence, basis = derive_confidence(transcript, probability, auto)
        return Transcription(
            transcript=transcript, selected_language=selected_language, language=mapped,
            language_code=detected or (None if auto else language_code), language_probability=probability,
            confidence=confidence, confidence_basis=basis, provider="sarvam", model=self.model, simulated=False,
            latency_ms=latency_ms, request_id=request_id, attempts=attempts)


_SENTENCE_END = re.compile(r"(?<=[.!?।])\s+")


def split_for_tts(text: str, limit: int) -> list[str]:
    """Chunks of at most ``limit`` characters, split at lines, then sentences, then spaces."""
    chunks: list[str] = []
    current = ""
    pieces: list[str] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        pieces += [p for p in _SENTENCE_END.split(line.strip()) if p] if len(line) > limit else [line.strip()]
    for piece in pieces:
        while len(piece) > limit:                       # one sentence longer than the limit
            cut = piece.rfind(" ", 0, limit)
            cut = cut if cut > 0 else limit
            if current:
                chunks.append(current)
                current = ""
            chunks.append(piece[:cut].strip())
            piece = piece[cut:].strip()
        candidate = f"{current}\n{piece}" if current else piece
        if len(candidate) <= limit:
            current = candidate
        else:
            chunks.append(current)
            current = piece
    if current:
        chunks.append(current)
    return chunks


class SarvamTextToSpeech:
    """Bulbul text-to-speech (REST, WAV output)."""

    name = "sarvam"
    simulated = False

    def __init__(self, settings: VoiceSettings, client: SarvamClient | None = None) -> None:
        self._settings = settings
        self._client = client or SarvamClient(settings)
        self.model = settings.tts_model

    def close(self) -> None:
        self._client.close()

    def synthesize(self, text: str, language: str) -> SpeechAudio:
        spoken = voice_language(language)
        if spoken is None:
            raise SpeechProviderError(SpeechErrorCode.UNSUPPORTED_LANGUAGE,
                                      f"no verified voice for {language}; the reply is shown as text only",
                                      provider="Sarvam text-to-speech")
        code = self._settings.hinglish_tts_language if language == "Hinglish" else spoken.tts_language_code
        chunks = split_for_tts(text, self._settings.tts_max_chars)
        if not chunks:
            raise SpeechProviderError(SpeechErrorCode.BAD_REQUEST, "there is no text to speak",
                                      provider="Sarvam text-to-speech")
        parts: list[bytes] = []
        latency_ms = attempts = 0
        for chunk in chunks:
            body, request_id, tries, took = self._client.post(TTS_PATH, provider="Sarvam text-to-speech", json={
                "text": chunk, "language_code": code, "model": self.model, "speaker": self._settings.tts_speaker,
                "pace": self._settings.tts_pace, "speech_sample_rate": self._settings.tts_sample_rate,
                "output_audio_codec": "wav", "enable_preprocessing": self._settings.tts_preprocessing})
            latency_ms += took
            attempts += tries
            audios = body.get("audios")
            if not isinstance(audios, list) or not audios or not all(isinstance(a, str) for a in audios):
                raise SpeechProviderError(SpeechErrorCode.MALFORMED_RESPONSE, "no audio in the response",
                                          provider="Sarvam text-to-speech", request_id=request_id, attempts=attempts)
            for encoded in audios:
                try:
                    decoded = base64.b64decode(encoded, validate=True)
                except (binascii.Error, ValueError):
                    raise SpeechProviderError(SpeechErrorCode.MALFORMED_RESPONSE, "the audio is not valid base64",
                                              provider="Sarvam text-to-speech", request_id=request_id) from None
                if decoded[:4] != b"RIFF":
                    raise SpeechProviderError(SpeechErrorCode.MALFORMED_RESPONSE, "the audio is not WAV",
                                              provider="Sarvam text-to-speech", request_id=request_id)
                parts.append(decoded)
        try:
            data = concatenate_wavs(parts)
        except Exception:  # noqa: BLE001 - any decoding problem is a malformed response
            raise SpeechProviderError(SpeechErrorCode.MALFORMED_RESPONSE, "the audio chunks could not be joined",
                                      provider="Sarvam text-to-speech") from None
        return SpeechAudio(data=data, media_type="audio/wav", sample_rate=self._settings.tts_sample_rate,
                           duration_seconds=wav_duration(data), provider="sarvam", model=self.model,
                           voice=self._settings.tts_speaker, language_code=code, simulated=False,
                           latency_ms=latency_ms, characters=len(text), requests=len(chunks), attempts=attempts)
