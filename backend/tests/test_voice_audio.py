"""Upload validation: type, signature, size, duration, silence; audio never appears in a repr."""

from __future__ import annotations

import io
import math
import wave

import pytest

from app.voice.audio import AudioClip, AudioRejected, concatenate_wavs, validate_audio, wav_bytes, wav_duration
from app.voice.scripted import chime
from app.voice.settings import VoiceSettings

SETTINGS = VoiceSettings()


def tone(seconds: float = 1.0, rate: int = 16000, amplitude: int = 3000) -> bytes:
    return wav_bytes([int(amplitude * math.sin(2 * math.pi * 440 * i / rate)) for i in range(int(seconds * rate))],
                     rate)


def test_a_16khz_mono_wav_is_accepted_with_its_duration_and_level():
    clip = validate_audio(tone(1.5), "audio/wav", SETTINGS)
    assert (clip.container, clip.sample_rate, clip.channels, clip.duration_seconds) == ("wav", 16000, 1, 1.5)
    assert clip.rms and clip.rms > 1000 and not clip.silent


@pytest.mark.parametrize("content_type", ["audio/wav", "audio/x-wav", "audio/wave", "AUDIO/WAV; codecs=1"])
def test_wav_content_type_variants_are_accepted(content_type):
    assert validate_audio(tone(), content_type, SETTINGS).container == "wav"


@pytest.mark.parametrize("content_type", [None, "", "text/plain", "application/octet-stream", "video/webm",
                                          "audio/flac", "image/png"])
def test_other_content_types_are_rejected_415(content_type):
    with pytest.raises(AudioRejected) as caught:
        validate_audio(tone(), content_type, SETTINGS)
    assert (caught.value.code, caught.value.http_status) == ("UNSUPPORTED_MEDIA_TYPE", 415)


@pytest.mark.parametrize("content_type, data", [
    ("audio/wav", b"OggS" + b"\0" * 100),
    ("audio/webm", b"RIFF\0\0\0\0WAVE" + b"\0" * 100),
    ("audio/ogg", b"\x1a\x45\xdf\xa3" + b"\0" * 100),
    ("audio/mpeg", b"not an mp3 at all"),
    ("audio/mp4", b"\0\0\0\x20moov" + b"\0" * 100),
])
def test_content_that_does_not_match_the_declared_type_is_rejected(content_type, data):
    with pytest.raises(AudioRejected) as caught:
        validate_audio(data, content_type, SETTINGS)
    assert (caught.value.code, caught.value.http_status) == ("CONTENT_MISMATCH", 415)


@pytest.mark.parametrize("content_type, data", [
    ("audio/webm", b"\x1a\x45\xdf\xa3" + b"\x01" * 400),
    ("audio/ogg", b"OggS" + b"\x01" * 400),
    ("audio/mpeg", b"ID3" + b"\x01" * 400),
    ("audio/mp4", b"\0\0\0\x20ftypM4A " + b"\x01" * 400),
])
def test_compressed_formats_pass_a_signature_and_size_check(content_type, data):
    clip = validate_audio(data, content_type, SETTINGS)
    assert clip.duration_seconds is None and clip.rms is None and not clip.silent


def test_empty_too_large_too_long_too_short_and_unreadable_recordings_are_rejected():
    cases = [
        (b"", "EMPTY_AUDIO", 422),
        (b"RIFF" + b"\0" * (SETTINGS.max_audio_bytes + 1), "AUDIO_TOO_LARGE", 413),
        (wav_bytes([0] * (16000 * 31), 16000), "AUDIO_TOO_LONG", 422),
        (tone(0.1), "AUDIO_TOO_SHORT", 422),
        (b"RIFF\x24\0\0\0WAVEjunkjunkjunk", "UNREADABLE_AUDIO", 422),
    ]
    for data, code, status in cases:
        with pytest.raises(AudioRejected) as caught:
            validate_audio(data, "audio/wav", SETTINGS)
        assert (caught.value.code, caught.value.http_status) == (code, status), code


def test_a_silent_recording_is_marked_silent():
    assert validate_audio(wav_bytes([0] * 16000, 16000), "audio/wav", SETTINGS).silent
    assert validate_audio(tone(1.0, amplitude=10), "audio/wav", SETTINGS).silent        # far below -60 dBFS
    assert not validate_audio(tone(1.0, amplitude=300), "audio/wav", SETTINGS).silent


def test_limits_come_from_settings():
    strict = VoiceSettings(max_audio_bytes=20_000, max_audio_seconds=2.0)
    with pytest.raises(AudioRejected, match="limit is 20000 bytes"):
        validate_audio(tone(1.0), "audio/wav", strict)
    with pytest.raises(AudioRejected, match="limit is 0.5 s per utterance"):
        validate_audio(tone(0.6, rate=8000), "audio/wav", VoiceSettings(max_audio_seconds=0.5, min_audio_seconds=0.1))


def test_audio_bytes_never_appear_in_a_repr():
    clip = validate_audio(tone(), "audio/wav", SETTINGS)
    assert "bytes=32044" in repr(clip) and "RIFF" not in repr(clip) and "\\x" not in repr(clip)
    assert repr(AudioClip()).startswith("AudioClip(container='wav', bytes=0")


def test_wav_chunks_are_joined_in_order_and_formats_must_match():
    joined = concatenate_wavs([tone(0.5), tone(0.25)])
    assert wav_duration(joined) == 0.75
    with wave.open(io.BytesIO(joined)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2)
    with pytest.raises(ValueError):
        concatenate_wavs([tone(0.5), tone(0.5, rate=22050)])


def test_the_simulated_chime_is_a_short_valid_wav():
    data = chime()
    assert data[:4] == b"RIFF" and 0.2 < wav_duration(data) < 0.5
