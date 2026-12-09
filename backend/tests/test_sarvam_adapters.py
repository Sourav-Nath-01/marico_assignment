"""Sarvam adapters against a fake HTTP transport: request shape, parsing, errors, retries, secrecy.

No request leaves the machine: every test uses ``httpx.MockTransport``.
"""

from __future__ import annotations

import base64
import json
import logging
import math

import httpx
import pytest

from app.voice.audio import validate_audio, wav_bytes, wav_duration
from app.voice.sarvam import SarvamClient, SarvamSpeechToText, SarvamTextToSpeech, split_for_tts
from app.voice.settings import VoiceSettings
from app.voice.speech import SpeechErrorCode, SpeechProviderError

KEY = "sk_test_NOT-A-REAL-SARVAM-KEY-123456"
SETTINGS = VoiceSettings(retry_backoff_seconds=0.01)


def tone(seconds: float = 1.0) -> bytes:
    return wav_bytes([int(3000 * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(int(seconds * 16000))],
                     16000)


CLIP = validate_audio(tone(), "audio/wav", SETTINGS)


class Recorder:
    """A fake Sarvam API: records every request and answers from a queue of responses."""

    def __init__(self, *responses: httpx.Response | Exception) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(item, Exception):
            raise item
        return item


def stt_ok(transcript: str = "पैराशूट 500 ml के 20 पीस", language_code: str | None = "hi-IN",
           probability: float | None = None) -> httpx.Response:
    return httpx.Response(200, json={"request_id": "req-stt-1", "transcript": transcript,
                                     "language_code": language_code, "language_probability": probability,
                                     "timestamps": None, "diarized_transcript": None})


def tts_ok(*wavs: bytes) -> httpx.Response:
    return httpx.Response(200, json={"request_id": "req-tts-1",
                                     "audios": [base64.b64encode(w).decode() for w in (wavs or (tone(0.5),))]})


def error(status: int, message: str = "problem", code: str = "invalid_request_error") -> httpx.Response:
    return httpx.Response(status, json={"error": {"message": message, "code": code, "request_id": "req-err"}})


@pytest.fixture
def key(monkeypatch):
    monkeypatch.setenv("SARVAM_API_KEY", KEY)


def client(fake: Recorder, sleeps: list[float] | None = None, settings: VoiceSettings = SETTINGS) -> SarvamClient:
    return SarvamClient(settings, transport=httpx.MockTransport(fake),
                        sleep=(sleeps.append if sleeps is not None else lambda _: None))


def form_fields(request: httpx.Request) -> dict[str, str]:
    """The text fields of a multipart body."""
    body = request.read().decode("latin-1")
    fields = {}
    for part in body.split("--" + request.headers["content-type"].split("boundary=")[1]):
        if 'name="' in part and "filename=" not in part:
            name = part.split('name="')[1].split('"')[0]
            fields[name] = part.split("\r\n\r\n", 1)[1].rsplit("\r\n", 1)[0]
    return fields


# ---------------------------------------------------------------------- speech-to-text


@pytest.mark.parametrize("selected, code, mode", [("Hindi", "hi-IN", "transcribe"), ("English", "en-IN", "transcribe"),
                                                  ("Hinglish", "hi-IN", "translit"), ("Auto", "unknown", "transcribe")])
def test_stt_request_follows_the_documented_shape(key, selected, code, mode):
    fake = Recorder(stt_ok())
    SarvamSpeechToText(SETTINGS, client(fake)).transcribe(CLIP, selected)
    [request] = fake.requests
    assert (request.method, str(request.url)) == ("POST", "https://api.sarvam.ai/speech-to-text")
    assert request.headers["api-subscription-key"] == KEY
    assert request.headers["content-type"].startswith("multipart/form-data; boundary=")
    assert form_fields(request) == {"model": "saaras:v4", "mode": mode, "language_code": code}
    body = request.read()
    assert b'name="file"; filename="utterance.wav"' in body and b"Content-Type: audio/wav" in body
    assert CLIP.data in body


def test_stt_keeps_the_original_transcript_exactly_and_reports_no_confidence_for_a_chosen_language(key):
    original = "  पैराशूट 500 ml के 20 पीस भेज दीजिए।  "
    result = SarvamSpeechToText(SETTINGS, client(Recorder(stt_ok(original)))).transcribe(CLIP, "Hindi")
    assert result.transcript == original                          # not stripped, not normalised, not translated
    assert (result.language, result.language_code, result.request_id) == ("Hindi", "hi-IN", "req-stt-1")
    assert result.confidence is None and "no transcript confidence" in result.confidence_basis
    assert not result.simulated and result.provider == "sarvam" and result.model == "saaras:v4"


def test_auto_detect_uses_language_probability_as_the_only_confidence_signal(key):
    stt = SarvamSpeechToText(SETTINGS, client(Recorder(stt_ok("send twenty pieces", "en-IN", 0.42))))
    result = stt.transcribe(CLIP, "Auto")
    assert (result.language, result.confidence, result.language_probability) == ("English", 0.42, 0.42)
    assert not result.unsupported_language


def test_auto_detect_of_an_unsupported_language_is_reported_not_replaced(key):
    result = SarvamSpeechToText(SETTINGS, client(Recorder(stt_ok("இருபது", "ta-IN", 0.97)))).transcribe(CLIP, "Auto")
    assert result.unsupported_language and result.language is None and result.language_code == "ta-IN"


def test_an_empty_transcript_has_confidence_zero(key):
    result = SarvamSpeechToText(SETTINGS, client(Recorder(stt_ok("", "hi-IN")))).transcribe(CLIP, "Hindi")
    assert result.confidence == 0.0 and "nothing was recognised" in result.confidence_basis


def test_an_unsupported_language_selection_makes_no_request(key):
    fake = Recorder(stt_ok())
    with pytest.raises(SpeechProviderError) as caught:
        SarvamSpeechToText(SETTINGS, client(fake)).transcribe(CLIP, "Tamil")
    assert caught.value.code is SpeechErrorCode.UNSUPPORTED_LANGUAGE and fake.requests == []


def test_without_a_key_nothing_is_sent(monkeypatch):
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    fake = Recorder(stt_ok())
    with pytest.raises(SpeechProviderError) as caught:
        SarvamSpeechToText(SETTINGS, client(fake)).transcribe(CLIP, "Hindi")
    assert caught.value.code is SpeechErrorCode.NOT_CONFIGURED and fake.requests == []


@pytest.mark.parametrize("body", [{"request_id": "x"}, {"transcript": 5}, ["not", "an", "object"]])
def test_a_malformed_stt_response_is_an_error(key, body):
    with pytest.raises(SpeechProviderError) as caught:
        SarvamSpeechToText(SETTINGS, client(Recorder(httpx.Response(200, json=body)))).transcribe(CLIP, "Hindi")
    assert caught.value.code is SpeechErrorCode.MALFORMED_RESPONSE


def test_invalid_language_probability_is_ignored(key):
    result = SarvamSpeechToText(SETTINGS, client(Recorder(stt_ok("hello there", "en-IN", 7)))).transcribe(CLIP,
                                                                                                          "Auto")
    assert result.language_probability is None and result.confidence is None


# ---------------------------------------------------------------------- errors, timeouts and retries


@pytest.mark.parametrize("status, code", [(400, SpeechErrorCode.BAD_REQUEST), (422, SpeechErrorCode.BAD_REQUEST),
                                          (401, SpeechErrorCode.AUTHENTICATION),
                                          (403, SpeechErrorCode.AUTHENTICATION)])
def test_client_errors_are_not_retried(key, status, code):
    fake, sleeps = Recorder(error(status, "Audio duration exceeds the maximum limit of 30 seconds")), []
    with pytest.raises(SpeechProviderError) as caught:
        SarvamSpeechToText(SETTINGS, client(fake, sleeps)).transcribe(CLIP, "Hindi")
    assert caught.value.code is code and caught.value.status == status and len(fake.requests) == 1 and sleeps == []
    assert not caught.value.retryable


def test_a_rate_limit_is_retried_with_backoff_and_then_succeeds(key):
    fake, sleeps = Recorder(error(429, code="rate_limit_exceeded_error"), stt_ok()), []
    result = SarvamSpeechToText(SETTINGS, client(fake, sleeps)).transcribe(CLIP, "Hindi")
    assert result.transcript and result.attempts == 2 and len(fake.requests) == 2 and sleeps == [0.01]


def test_server_errors_are_retried_up_to_the_limit_then_reported(key):
    fake, sleeps = Recorder(error(503, "Service Overloaded")), []
    with pytest.raises(SpeechProviderError) as caught:
        SarvamSpeechToText(SETTINGS, client(fake, sleeps)).transcribe(CLIP, "Hindi")
    assert caught.value.code is SpeechErrorCode.SERVER_ERROR and caught.value.retryable
    assert caught.value.attempts == 3 and len(fake.requests) == 3 and sleeps == [0.01, 0.02]   # exponential


def test_a_timeout_is_retried_then_reported_as_a_timeout(key):
    fake, sleeps = Recorder(httpx.ReadTimeout("slow")), []
    with pytest.raises(SpeechProviderError) as caught:
        SarvamSpeechToText(SETTINGS, client(fake, sleeps)).transcribe(CLIP, "Hindi")
    assert caught.value.code is SpeechErrorCode.TIMEOUT and len(fake.requests) == 3
    assert "did not answer within 20 s" in caught.value.message


def test_a_timeout_followed_by_success_recovers(key):
    fake = Recorder(httpx.ConnectTimeout("slow"), stt_ok())
    assert SarvamSpeechToText(SETTINGS, client(fake)).transcribe(CLIP, "Hindi").attempts == 2


def test_a_connection_failure_is_reported(key):
    with pytest.raises(SpeechProviderError) as caught:
        SarvamSpeechToText(SETTINGS, client(Recorder(httpx.ConnectError("refused")))).transcribe(CLIP, "Hindi")
    assert caught.value.code is SpeechErrorCode.CONNECTION


def test_retries_can_be_switched_off(key):
    fake = Recorder(error(500))
    with pytest.raises(SpeechProviderError):
        SarvamSpeechToText(SETTINGS, client(fake, settings=VoiceSettings(max_retries=0))).transcribe(CLIP, "Hindi")
    assert len(fake.requests) == 1


def test_the_configured_timeouts_reach_the_http_client():
    http = SarvamClient(VoiceSettings(timeout_seconds=7, connect_timeout_seconds=2))._http
    assert (http.timeout.read, http.timeout.connect) == (7, 2)


def test_the_key_never_appears_in_errors_logs_or_reprs(key, caplog):
    caplog.set_level(logging.DEBUG)
    fake = Recorder(error(400, f"echoed {KEY} back"), error(403), stt_ok())
    stt = SarvamSpeechToText(SETTINGS, client(fake))
    messages = []
    for _ in range(2):
        with pytest.raises(SpeechProviderError) as caught:
            stt.transcribe(CLIP, "Hindi")
        messages.append(str(caught.value))
    stt.transcribe(CLIP, "Hindi")
    assert "[redacted]" in messages[0]
    assert all(KEY not in m for m in messages) and KEY not in caplog.text and KEY not in repr(stt._client)
    assert "पैराशूट" not in caplog.text                       # transcripts are not logged either


# ---------------------------------------------------------------------- text-to-speech


@pytest.mark.parametrize("language, code", [("Hindi", "hi-IN"), ("English", "en-IN"), ("Hinglish", "hi-IN")])
def test_tts_request_follows_the_documented_shape(key, language, code):
    fake = Recorder(tts_ok())
    audio = SarvamTextToSpeech(SETTINGS, client(fake)).synthesize("Namaste", language)
    [request] = fake.requests
    assert (request.method, str(request.url)) == ("POST", "https://api.sarvam.ai/text-to-speech")
    assert request.headers["api-subscription-key"] == KEY
    assert json.loads(request.read()) == {
        "text": "Namaste", "language_code": code, "model": "bulbul:v3", "speaker": "shubh", "pace": 1.0,
        "speech_sample_rate": 22050, "output_audio_codec": "wav", "enable_preprocessing": False}
    assert audio.data[:4] == b"RIFF" and audio.language_code == code and not audio.simulated
    assert (audio.provider, audio.model, audio.voice) == ("sarvam", "bulbul:v3", "shubh")


def test_tts_settings_are_configurable(key):
    fake = Recorder(tts_ok())
    settings = VoiceSettings(tts_model="bulbul:v4-flash", tts_speaker="shubh_enhi_ads", tts_pace=1.2,
                             tts_sample_rate=24000, tts_preprocessing=True, hinglish_tts_language="en-IN")
    SarvamTextToSpeech(settings, client(fake, settings=settings)).synthesize("Kya aap confirm karte hain?",
                                                                             "Hinglish")
    sent = json.loads(fake.requests[0].read())
    assert (sent["model"], sent["speaker"], sent["pace"], sent["speech_sample_rate"], sent["enable_preprocessing"],
            sent["language_code"]) == ("bulbul:v4-flash", "shubh_enhi_ads", 1.2, 24000, True, "en-IN")


def test_long_replies_are_split_under_the_limit_and_the_audio_joined_in_order(key):
    lines = [f"{n}. Parachute Coconut Oil 500 ml (P001): 20 piece, ₹176 per piece = ₹3520" for n in range(1, 61)]
    text = "\n".join(lines)
    assert len(text) > 2500
    fake = Recorder(tts_ok(tone(0.5)))
    audio = SarvamTextToSpeech(SETTINGS, client(fake)).synthesize(text, "Hinglish")
    sent = [json.loads(r.read())["text"] for r in fake.requests]
    assert len(sent) == audio.requests >= 2 and all(len(s) <= 2500 for s in sent)
    assert "\n".join(sent) == text                               # nothing lost, nothing reordered
    assert wav_duration(audio.data) == 0.5 * len(sent)


def test_split_for_tts_breaks_overlong_sentences_at_spaces():
    chunks = split_for_tts(("word " * 1200).strip(), 2500)
    assert all(len(c) <= 2500 for c in chunks) and " ".join(chunks).split() == ["word"] * 1200
    assert split_for_tts("  \n  ", 2500) == []


def test_tts_for_an_unsupported_language_makes_no_request(key):
    fake = Recorder(tts_ok())
    for language in ("Tamil", "Marathi", "Bengali"):
        with pytest.raises(SpeechProviderError) as caught:
            SarvamTextToSpeech(SETTINGS, client(fake)).synthesize("vanakkam", language)
        assert caught.value.code is SpeechErrorCode.UNSUPPORTED_LANGUAGE and "no verified voice" in caught.value.message
    assert fake.requests == []


@pytest.mark.parametrize("body", [{"request_id": "x"}, {"audios": []}, {"audios": ["%%%not base64%%%"]},
                                  {"audios": [base64.b64encode(b"ID3 an mp3").decode()]}])
def test_malformed_tts_responses_are_errors(key, body):
    with pytest.raises(SpeechProviderError) as caught:
        SarvamTextToSpeech(SETTINGS, client(Recorder(httpx.Response(200, json=body)))).synthesize("hi", "English")
    assert caught.value.code is SpeechErrorCode.MALFORMED_RESPONSE


def test_tts_retries_a_server_error(key):
    fake = Recorder(error(500), tts_ok())
    assert SarvamTextToSpeech(SETTINGS, client(fake)).synthesize("hello", "English").attempts == 2
