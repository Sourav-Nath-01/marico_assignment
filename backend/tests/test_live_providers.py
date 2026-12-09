"""Opt-in checks against the real providers. They make PAID requests, so they are skipped unless
deliberately enabled:

    MARICO_RUN_LIVE_TESTS=1  SARVAM_API_KEY=...            -> the Sarvam round trips
    MARICO_RUN_LIVE_TESTS=1  SARVAM_API_KEY=...  ANTHROPIC_API_KEY=... (or `ant auth login`)
                                                           -> also one LIVE voice turn through the API

Credentials are read from the environment by the adapters and never printed.
"""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from app.agent.settings import credential_source, get_agent_settings
from app.api.app import create_app
from app.api.calls import ApiSettings, CallManager
from app.voice.audio import validate_audio
from app.voice.sarvam import SarvamSpeechToText, SarvamTextToSpeech
from app.voice.settings import VoiceSettings, sarvam_key_present

ENABLED = os.environ.get("MARICO_RUN_LIVE_TESTS", "0").strip() == "1"
pytestmark = pytest.mark.skipif(not (ENABLED and sarvam_key_present()),
                                reason="live provider tests are off (set MARICO_RUN_LIVE_TESTS=1 and SARVAM_API_KEY)")


@pytest.mark.parametrize(("language", "text", "expect_any"), [
    ("Hindi", "पैराशूट नारियल तेल पाँच सौ एमएल के बीस पीस भेज दीजिए।", ("पैराशूट", "बीस", "20")),
    ("English", "Please send twenty pieces of Parachute coconut oil, five hundred millilitre.",
     ("parachute", "twenty", "20")),
])
def test_sarvam_speech_round_trip(language, text, expect_any):
    voice = VoiceSettings.from_env()
    speech = SarvamTextToSpeech(voice).synthesize(text, language)
    assert speech.simulated is False and speech.data[:4] == b"RIFF" and speech.duration_seconds > 0.5
    clip = validate_audio(speech.data, "audio/wav", voice)
    heard = SarvamSpeechToText(voice).transcribe(clip, language)
    assert heard.simulated is False and heard.transcript.strip()
    assert any(word in heard.transcript.casefold() for word in expect_any), heard.transcript


@pytest.mark.skipif(credential_source() is None, reason="no Anthropic credential in the environment")
def test_live_voice_turn_through_the_api(scratch_settings):
    voice = VoiceSettings.from_env()
    manager = CallManager(scratch_settings, api=ApiSettings(live_enabled=True), voice=voice,
                          agent_settings=get_agent_settings())
    recording = SarvamTextToSpeech(voice).synthesize("हाँ जी, आनंद स्टोर्स से बोल रहा हूँ।", "Hindi").data
    with TestClient(create_app(manager)) as client:
        start = client.post("/api/calls/start", json={"retailer_id": "R039", "mode": "LIVE"})
        assert start.status_code == 200, start.text
        call_id = start.json()["call_id"]
        turn = client.post(f"/api/calls/{call_id}/turn/audio", files={"audio": ("turn.wav", recording, "audio/wav")},
                           data={"language": "Hindi"})
        assert turn.status_code == 200, turn.text
        body = turn.json()
        assert body["status"] == "OK" and body["transcription"]["simulated"] is False
        assert body["agent_text"].strip() and body["latency"]["llm_requests"] >= 1
        client.post(f"/api/calls/{call_id}/end")
