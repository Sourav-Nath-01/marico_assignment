"""SIMULATED speech providers: no network, no cost, deterministic.

* :class:`ScriptedSpeechToText` does not transcribe anything. The uploaded audio is
  validated like a real upload, and the "transcript" is the demo scenario's next
  retailer line, with that line's scripted transcript confidence (e.g. 0.35 for the
  unclear-speech scenario). Every result is marked ``simulated``.
* :class:`ScriptedTextToSpeech` synthesises no speech. It returns a short two-tone
  chime (a valid WAV) so the console's playback path is exercised; the console labels
  it as simulated audio.
"""

from __future__ import annotations

import math
from collections.abc import Callable

from app.voice.audio import AudioClip, wav_bytes, wav_duration
from app.voice.speech import AUTO, SpeechAudio, SpeechErrorCode, SpeechProviderError, Transcription, voice_language

CHIME_RATE = 16000


def chime() -> bytes:
    """Two soft notes (0.12 s each) - a placeholder that is obviously not speech."""
    samples: list[int] = []
    for freq in (660.0, 880.0):
        n = int(CHIME_RATE * 0.12)
        for i in range(n):
            envelope = math.sin(math.pi * i / n)          # fade in and out, no clicks
            samples.append(int(6000 * envelope * math.sin(2 * math.pi * freq * i / CHIME_RATE)))
        samples += [0] * int(CHIME_RATE * 0.04)
    return wav_bytes(samples, CHIME_RATE)


_CHIME = chime()


class ScriptedSpeechToText:
    name = "scripted"
    model = "scenario-script"
    simulated = True

    def __init__(self, next_line: Callable[[], tuple[str, float | None]]) -> None:
        self._next_line = next_line
        self.calls = 0

    def transcribe(self, clip: AudioClip, selected_language: str) -> Transcription:
        self.calls += 1
        if selected_language != AUTO and voice_language(selected_language) is None:
            raise SpeechProviderError(SpeechErrorCode.UNSUPPORTED_LANGUAGE,
                                      f"speech recognition for {selected_language} is not supported here",
                                      provider="scripted speech-to-text")
        text, confidence = self._next_line()
        basis = ("SIMULATED: the demo script's next line (the recording was validated, not transcribed)"
                 + ("; scripted transcript confidence" if confidence is not None else ""))
        return Transcription(transcript=text, selected_language=selected_language,
                             language=None if selected_language == AUTO else selected_language,
                             language_code=None, language_probability=None, confidence=confidence,
                             confidence_basis=basis, provider="scripted", model=self.model, simulated=True)


class ScriptedTextToSpeech:
    name = "scripted"
    model = "chime"
    simulated = True

    def __init__(self) -> None:
        self.calls = 0

    def synthesize(self, text: str, language: str) -> SpeechAudio:
        self.calls += 1
        spoken = voice_language(language)
        if spoken is None:
            raise SpeechProviderError(SpeechErrorCode.UNSUPPORTED_LANGUAGE,
                                      f"no verified voice for {language}; the reply is shown as text only",
                                      provider="scripted text-to-speech")
        return SpeechAudio(data=_CHIME, media_type="audio/wav", sample_rate=CHIME_RATE,
                           duration_seconds=wav_duration(_CHIME), provider="scripted", model=self.model,
                           voice="none (simulated chime)", language_code=spoken.tts_language_code, simulated=True,
                           characters=len(text))
