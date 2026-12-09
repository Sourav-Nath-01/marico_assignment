"""Validation of an uploaded utterance. Audio stays in memory and is never written by this module.

The browser console records 16 kHz mono 16-bit PCM WAV, which can be checked exactly
here (duration, silence). WebM, Ogg, MP3 and MP4 uploads (accepted by Sarvam) are
accepted for API clients after a size and signature check; their duration is checked
by the provider (30 s REST limit).
"""

from __future__ import annotations

import io
import math
import struct
import wave
from array import array
from dataclasses import dataclass

from app.voice.settings import VoiceSettings

# content type (without parameters) -> container
ALLOWED_CONTENT_TYPES = {
    "audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav", "audio/vnd.wave": "wav",
    "audio/webm": "webm", "audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/mp4": "mp4",
}
EXTENSIONS = {"wav": "wav", "webm": "webm", "ogg": "ogg", "mp3": "mp3", "mp4": "m4a"}


class AudioRejected(ValueError):
    """The upload is not an acceptable utterance. ``http_status`` is the response status to use."""

    def __init__(self, code: str, message: str, http_status: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


@dataclass(frozen=True)
class AudioClip:
    data: bytes = b""
    container: str = "wav"
    content_type: str = "audio/wav"
    duration_seconds: float | None = None
    sample_rate: int | None = None
    channels: int | None = None
    rms: int | None = None            # 16-bit PCM WAV only

    @property
    def silent(self) -> bool:
        return False if self.rms is None else self.rms <= 0

    @property
    def filename(self) -> str:
        return f"utterance.{EXTENSIONS[self.container]}"

    def __repr__(self) -> str:        # never dump audio bytes into logs or tracebacks
        return (f"AudioClip(container={self.container!r}, bytes={len(self.data)}, "
                f"duration_seconds={self.duration_seconds!r}, sample_rate={self.sample_rate!r})")


def _signature_matches(container: str, data: bytes) -> bool:
    if container == "wav":
        return data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    if container == "webm":
        return data[:4] == b"\x1a\x45\xdf\xa3"
    if container == "ogg":
        return data[:4] == b"OggS"
    if container == "mp3":
        return data[:3] == b"ID3" or (len(data) > 1 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0)
    if container == "mp4":
        return data[4:8] == b"ftyp"
    return False


def _rms16(frames: bytes) -> int:
    samples = array("h")
    samples.frombytes(frames[: len(frames) - len(frames) % 2])
    if not samples:
        return 0
    return int(math.sqrt(sum(s * s for s in samples) / len(samples)))


def validate_audio(data: bytes, content_type: str | None, settings: VoiceSettings) -> AudioClip:
    """Check type, signature, size and (for WAV) duration and silence. Raises :class:`AudioRejected`."""
    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    container = ALLOWED_CONTENT_TYPES.get(media_type)
    if container is None:
        raise AudioRejected("UNSUPPORTED_MEDIA_TYPE",
                            f"audio type {media_type or 'missing'!r} is not accepted; send audio/wav (16 kHz mono "
                            f"recommended), audio/webm, audio/ogg, audio/mpeg or audio/mp4", 415)
    if not data:
        raise AudioRejected("EMPTY_AUDIO", "the recording is empty", 422)
    if len(data) > settings.max_audio_bytes:
        raise AudioRejected("AUDIO_TOO_LARGE", f"the recording is {len(data)} bytes; the limit is "
                                               f"{settings.max_audio_bytes} bytes", 413)
    if not _signature_matches(container, data):
        raise AudioRejected("CONTENT_MISMATCH", f"the file content is not {media_type}", 415)
    if container != "wav":
        return AudioClip(data=data, container=container, content_type=media_type)
    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            channels, width, rate, frames = (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(),
                                             wav.getnframes())
            pcm = wav.readframes(frames)
    except (wave.Error, EOFError, RuntimeError, struct.error, ValueError):
        raise AudioRejected("UNREADABLE_AUDIO", "the WAV file could not be read", 422) from None
    if rate <= 0 or channels <= 0:
        raise AudioRejected("UNREADABLE_AUDIO", "the WAV header is invalid", 422)
    duration = frames / rate
    if duration > settings.max_audio_seconds:
        raise AudioRejected("AUDIO_TOO_LONG", f"the recording is {duration:.1f} s; the limit is "
                                              f"{settings.max_audio_seconds:g} s per utterance", 422)
    if duration < settings.min_audio_seconds:
        raise AudioRejected("AUDIO_TOO_SHORT", f"the recording is {duration:.2f} s; hold the microphone button "
                                               f"while speaking", 422)
    rms = _rms16(pcm) if width == 2 else None
    if rms is not None and rms <= settings.silence_rms:
        rms = 0
    return AudioClip(data=data, container="wav", content_type="audio/wav", duration_seconds=round(duration, 3),
                     sample_rate=rate, channels=channels, rms=rms)


def wav_bytes(samples: list[int] | array, sample_rate: int) -> bytes:
    """16-bit mono PCM WAV from integer samples."""
    pcm = array("h", samples).tobytes()
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)
    return out.getvalue()


def concatenate_wavs(parts: list[bytes]) -> bytes:
    """Join WAV files with identical formats (one TTS reply synthesised in chunks)."""
    if len(parts) == 1:
        return parts[0]
    params = None
    frames = []
    for part in parts:
        with wave.open(io.BytesIO(part), "rb") as wav:
            current = (wav.getnchannels(), wav.getsampwidth(), wav.getframerate())
            if params is not None and current != params:
                raise ValueError("audio chunks have different formats")
            params = current
            frames.append(wav.readframes(wav.getnframes()))
    assert params is not None
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(params[0])
        wav.setsampwidth(params[1])
        wav.setframerate(params[2])
        wav.writeframes(b"".join(frames))
    return out.getvalue()


def wav_duration(data: bytes) -> float | None:
    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            return round(wav.getnframes() / wav.getframerate(), 3)
    except (wave.Error, EOFError, RuntimeError, struct.error, ValueError, ZeroDivisionError):
        return None
