"""Voice settings from environment variables.

The Sarvam API key is never read into these settings: :func:`sarvam_key_present` only
says whether ``SARVAM_API_KEY`` is set, and the Sarvam client reads the value itself
when it builds a request header. The value is never printed or logged.

==================================  ======================  ==========================================
Variable                            Default                 Meaning
==================================  ======================  ==========================================
SARVAM_API_KEY                      (none)                  Sarvam API subscription key (LIVE voice)
SARVAM_BASE_URL                     https://api.sarvam.ai   API base URL
SARVAM_STT_MODEL                    saaras:v4               speech-to-text model
SARVAM_TTS_MODEL                    bulbul:v3               text-to-speech model (or bulbul:v4-flash)
SARVAM_TTS_SPEAKER                  shubh                   voice; must belong to the TTS model
SARVAM_TTS_SAMPLE_RATE              22050                   output sample rate (Hz)
SARVAM_TTS_PACE                     1.0                     0.5 - 2.0
SARVAM_TTS_PREPROCESSING            0                       1 = Sarvam text normalisation
SARVAM_HINGLISH_TTS_LANGUAGE        hi-IN                   voice language used for Hinglish replies
SARVAM_TIMEOUT_SECONDS              20                      per HTTP request (read)
SARVAM_CONNECT_TIMEOUT_SECONDS      5                       per HTTP request (connect)
SARVAM_MAX_RETRIES                  2                       retries on timeouts, 429 and 5xx
MARICO_VOICE_MAX_AUDIO_BYTES        2000000                 largest accepted upload
MARICO_VOICE_MAX_AUDIO_SECONDS      30                      longest accepted utterance (Sarvam REST limit)
MARICO_VOICE_MIN_AUDIO_SECONDS      0.3                     shorter recordings are rejected
MARICO_VOICE_SILENCE_RMS            30                      16-bit RMS under which a WAV is silence
==================================  ======================  ==========================================

Validation. Every value is checked when the settings are built; an invalid one raises
``ValueError`` naming the variable. Model IDs must have the documented form:
``saaras:v<N>`` for speech-to-text (the adapter sends the Saaras ``mode`` field) and
``bulbul:v<N>`` or ``bulbul:v<N>-<variant>`` for text-to-speech. Whether a speaker
belongs to a model is checked by Sarvam (a mismatch is a 400, shown as a voice error).
An empty variable means the default. ``tts_max_chars`` (2,500) and the 30-second
utterance ceiling are Sarvam REST limits, not tuning knobs.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

STT_MODEL_ID = re.compile(r"^saaras:v\d+(?:\.\d+)?$")
TTS_MODEL_ID = re.compile(r"^bulbul:v\d+(?:\.\d+)?(?:-[a-z0-9]+)?$")
SPEAKER_ID = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def sarvam_key_present() -> bool:
    """Whether a Sarvam key is configured. Never the value."""
    return bool(os.environ.get("SARVAM_API_KEY", "").strip())


def _float(name: str, default: float, low: float, high: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number from {low:g} to {high:g}, got {raw!r}") from None
    if not low <= value <= high:
        raise ValueError(f"{name} must be a number from {low:g} to {high:g}, got {raw!r}")
    return value


def _int(name: str, default: int, low: int, high: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    if not (raw.isascii() and raw.isdigit()) or not low <= int(raw) <= high:
        raise ValueError(f"{name} must be a whole number from {low} to {high}, got {raw!r}")
    return int(raw)


def _matching(name: str, default: str, pattern: re.Pattern[str], example: str) -> str:
    value = os.environ.get(name, "").strip() or default
    if not pattern.match(value):
        raise ValueError(f"{name} must look like {example!r}, got {value!r}")
    return value


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"{name} must be 0 or 1")


@dataclass(frozen=True)
class VoiceSettings:
    sarvam_base_url: str = "https://api.sarvam.ai"
    stt_model: str = "saaras:v4"
    tts_model: str = "bulbul:v3"
    tts_speaker: str = "shubh"
    tts_sample_rate: int = 22050
    tts_pace: float = 1.0
    tts_preprocessing: bool = False
    hinglish_tts_language: str = "hi-IN"
    timeout_seconds: float = 20.0
    connect_timeout_seconds: float = 5.0
    max_retries: int = 2
    retry_backoff_seconds: float = 0.5
    max_audio_bytes: int = 2_000_000
    max_audio_seconds: float = 30.0
    min_audio_seconds: float = 0.3
    silence_rms: int = 30
    tts_max_chars: int = 2500          # Sarvam REST limit per request

    @classmethod
    def from_env(cls) -> VoiceSettings:
        rate = _int("SARVAM_TTS_SAMPLE_RATE", 22050, 8000, 48000)
        if rate not in (8000, 16000, 22050, 24000, 32000, 44100, 48000):
            raise ValueError("SARVAM_TTS_SAMPLE_RATE must be one of 8000, 16000, 22050, 24000, 32000, 44100, 48000")
        hinglish = os.environ.get("SARVAM_HINGLISH_TTS_LANGUAGE", "hi-IN").strip() or "hi-IN"
        if hinglish not in ("hi-IN", "en-IN"):
            raise ValueError("SARVAM_HINGLISH_TTS_LANGUAGE must be hi-IN or en-IN")
        base_url = os.environ.get("SARVAM_BASE_URL", "").strip().rstrip("/") or "https://api.sarvam.ai"
        if not base_url.startswith(("https://", "http://")):
            raise ValueError(f"SARVAM_BASE_URL must start with https:// (or http:// for a local test server), "
                             f"got {base_url!r}")
        min_seconds = _float("MARICO_VOICE_MIN_AUDIO_SECONDS", 0.3, 0.0, 5.0)
        max_seconds = _float("MARICO_VOICE_MAX_AUDIO_SECONDS", 30.0, 1.0, 30.0)
        if min_seconds >= max_seconds:
            raise ValueError("MARICO_VOICE_MIN_AUDIO_SECONDS must be shorter than MARICO_VOICE_MAX_AUDIO_SECONDS")
        return cls(
            sarvam_base_url=base_url,
            stt_model=_matching("SARVAM_STT_MODEL", "saaras:v4", STT_MODEL_ID, "saaras:v4"),
            tts_model=_matching("SARVAM_TTS_MODEL", "bulbul:v3", TTS_MODEL_ID, "bulbul:v3"),
            tts_speaker=_matching("SARVAM_TTS_SPEAKER", "shubh", SPEAKER_ID, "shubh"),
            tts_sample_rate=rate,
            tts_pace=_float("SARVAM_TTS_PACE", 1.0, 0.5, 2.0),
            tts_preprocessing=_flag("SARVAM_TTS_PREPROCESSING", False),
            hinglish_tts_language=hinglish,
            timeout_seconds=_float("SARVAM_TIMEOUT_SECONDS", 20.0, 1.0, 120.0),
            connect_timeout_seconds=_float("SARVAM_CONNECT_TIMEOUT_SECONDS", 5.0, 0.5, 60.0),
            max_retries=_int("SARVAM_MAX_RETRIES", 2, 0, 5),
            max_audio_bytes=_int("MARICO_VOICE_MAX_AUDIO_BYTES", 2_000_000, 10_000, 10_000_000),
            max_audio_seconds=max_seconds,
            min_audio_seconds=min_seconds,
            silence_rms=_int("MARICO_VOICE_SILENCE_RMS", 30, 0, 2000),
        )
