"""Speech provider contracts, the voice language table and speech errors.

Voice languages: **Hindi, English and Hinglish** only. They are the languages that have
both a speech-recognition mapping and a speech-output mapping here *and* reviewed
read-back templates in Phase 4. Sarvam recognises and speaks more Indian languages, but
none has been verified end to end for this agent, so none is offered. A detected or
requested language outside the table is never silently replaced: the API reports it and
offers a supported-language switch or a person.

Transcript confidence: Sarvam's REST speech-to-text returns **no** transcript confidence.
The only provider signal is ``language_probability``, returned when the language is
auto-detected. :func:`derive_confidence` therefore reports:

* 0.0 for an empty transcript (nothing recognised);
* ``language_probability`` when the language was auto-detected;
* ``None`` otherwise (unknown; the Phase 4 domain checks - SKU resolution, quantity
  normalisation, strict confirmation - remain the guard against misrecognition).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol

from app.voice.audio import AudioClip

AUTO = "Auto"


@dataclass(frozen=True)
class VoiceLanguage:
    name: str                 # the Phase 4 conversation language
    stt_language_code: str    # Sarvam speech-to-text language_code
    stt_mode: str             # Sarvam speech-to-text mode
    tts_language_code: str    # Sarvam text-to-speech language_code
    note: str


VOICE_LANGUAGES: dict[str, VoiceLanguage] = {
    "Hindi": VoiceLanguage("Hindi", "hi-IN", "transcribe", "hi-IN", "Devanagari transcript; Hindi voice"),
    "English": VoiceLanguage("English", "en-IN", "transcribe", "en-IN", "Indian English transcript and voice"),
    "Hinglish": VoiceLanguage("Hinglish", "hi-IN", "translit", "hi-IN",
                              "Hindi speech transcribed in Latin script (translit mode); replies voiced with the "
                              "Hindi voice - pronunciation of romanised Hindi is unverified"),
}
STT_SELECTIONS = (*VOICE_LANGUAGES, AUTO)       # what the console offers for speech recognition

# Sarvam BCP-47 codes -> names, to explain an unsupported detection (Saaras v4 list).
SARVAM_LANGUAGE_NAMES = {
    "hi-IN": "Hindi", "en-IN": "English", "bn-IN": "Bengali", "kn-IN": "Kannada", "ml-IN": "Malayalam",
    "mr-IN": "Marathi", "od-IN": "Odia", "pa-IN": "Punjabi", "ta-IN": "Tamil", "te-IN": "Telugu",
    "gu-IN": "Gujarati", "as-IN": "Assamese", "ur-IN": "Urdu", "ne-IN": "Nepali", "kok-IN": "Konkani",
    "ks-IN": "Kashmiri", "sd-IN": "Sindhi", "sa-IN": "Sanskrit", "sat-IN": "Santali", "mni-IN": "Manipuri",
    "brx-IN": "Bodo", "mai-IN": "Maithili", "doi-IN": "Dogri",
}
AUTO_DETECT_SUPPORTED = {"hi-IN": "Hindi", "en-IN": "English"}


def voice_language(name: str) -> VoiceLanguage | None:
    return VOICE_LANGUAGES.get(name)


class SpeechErrorCode(StrEnum):
    NOT_CONFIGURED = "NOT_CONFIGURED"
    TIMEOUT = "TIMEOUT"
    CONNECTION = "CONNECTION"
    RATE_LIMITED = "RATE_LIMITED"
    AUTHENTICATION = "AUTHENTICATION"
    BAD_REQUEST = "BAD_REQUEST"
    SERVER_ERROR = "SERVER_ERROR"
    MALFORMED_RESPONSE = "MALFORMED_RESPONSE"
    UNSUPPORTED_LANGUAGE = "UNSUPPORTED_LANGUAGE"


RETRYABLE = frozenset({SpeechErrorCode.TIMEOUT, SpeechErrorCode.CONNECTION, SpeechErrorCode.RATE_LIMITED,
                       SpeechErrorCode.SERVER_ERROR})


class SpeechProviderError(RuntimeError):
    """A speech provider failed. The message is safe to show: it never contains credentials."""

    def __init__(self, code: SpeechErrorCode, message: str, *, provider: str, status: int | None = None,
                 request_id: str | None = None, attempts: int = 1) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.provider = provider
        self.status = status
        self.request_id = request_id
        self.attempts = attempts

    @property
    def retryable(self) -> bool:
        return self.code in RETRYABLE


@dataclass(frozen=True)
class Transcription:
    transcript: str                       # exactly as the provider returned it (the original transcript)
    selected_language: str                # Hindi | English | Hinglish | Auto
    language: str | None                  # conversation language it maps to; None if unsupported/unknown
    language_code: str | None             # provider's code (e.g. hi-IN), if any
    language_probability: float | None
    confidence: float | None
    confidence_basis: str
    provider: str
    model: str
    simulated: bool
    latency_ms: int = 0
    request_id: str | None = None
    attempts: int = 1

    @property
    def unsupported_language(self) -> bool:
        return self.language_code is not None and self.language is None


@dataclass(frozen=True)
class SpeechAudio:
    data: bytes = field(repr=False)
    media_type: str
    sample_rate: int | None
    duration_seconds: float | None
    provider: str
    model: str
    voice: str
    language_code: str
    simulated: bool
    latency_ms: int = 0
    characters: int = 0
    requests: int = 1
    attempts: int = 1


class SpeechToText(Protocol):
    name: str
    model: str
    simulated: bool

    def transcribe(self, clip: AudioClip, selected_language: str) -> Transcription: ...


class TextToSpeech(Protocol):
    name: str
    model: str
    simulated: bool

    def synthesize(self, text: str, language: str) -> SpeechAudio: ...


def derive_confidence(transcript: str, language_probability: float | None,
                      auto_detected: bool) -> tuple[float | None, str]:
    """(confidence, basis). Sarvam REST returns no transcript confidence; see the module docstring."""
    if not transcript.strip():
        return 0.0, "nothing was recognised in the recording"
    if auto_detected and language_probability is not None:
        return float(language_probability), "Sarvam language_probability (auto-detect); no transcript confidence"
    return None, "not provided: Sarvam speech-to-text returns no transcript confidence"
