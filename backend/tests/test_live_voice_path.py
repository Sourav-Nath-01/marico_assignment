"""The LIVE voice path with the real adapters on every side, against fake provider APIs.

    recording upload -> FastAPI -> audio validation
      -> SarvamSpeechToText   (real adapter, fake Sarvam API over httpx.MockTransport)
      -> CallAgent            (real orchestrator, guards, tools, order service, database)
      -> AnthropicProvider    (real adapter and the real ``anthropic`` SDK, fake Messages API
                               over httpx2.MockTransport)
      -> SarvamTextToSpeech   (real adapter, fake Sarvam API)
      -> base64 WAV in the response -> next utterance continues the same session

The fake Messages API answers with a demo scenario's scripted responses in the API wire
format, and the fake speech-to-text returns that scenario's retailer lines, so the run is
deterministic. These tests prove the plumbing, the request and response formats and the
safety behaviour - not recognition quality or the model's judgement. No request leaves the
machine and nothing is paid for.
"""

from __future__ import annotations

import base64
import itertools
import json
import logging
import sqlite3

import anthropic
import httpx
import httpx2
import pytest
from fastapi.testclient import TestClient
from voice_helpers import FAKE_ANTHROPIC_KEY, FAKE_SARVAM_KEY, FakeSarvam, error, form_fields, noise, stt_ok, tone

from app.agent.anthropic_provider import AnthropicProvider
from app.agent.provider import ProviderError, ProviderRequest
from app.agent.scripted_provider import ScriptedProvider
from app.agent.settings import AgentSettings
from app.agent.tools import MAX_STRICT_TOOLS
from app.api.app import create_app
from app.api.calls import ApiSettings, CallManager
from app.api.demos import ALL_SCENARIOS_BY_ID
from app.voice.sarvam import SarvamClient, SarvamSpeechToText, SarvamTextToSpeech
from app.voice.scripted import ScriptedSpeechToText, ScriptedTextToSpeech
from app.voice.settings import VoiceSettings

REPLY_WAV = tone(0.4, rate=22050, frequency=330.0)      # what the fake text-to-speech "speaks"
UNREACHABLE = "http://127.0.0.1:9"                     # nothing listens here: a stray request fails locally


def line(scenario_id: str, number: int) -> str:
    return ALL_SCENARIOS_BY_ID[scenario_id].turns[number - 1].says


def ok(response) -> dict:
    assert response.status_code == 200, response.text
    return response.json()


def fails(response, status: int, code: str) -> dict:
    assert response.status_code == status, response.text
    body = response.json()["error"]
    assert body["code"] == code, body
    return body


def tts_reply() -> httpx.Response:
    return httpx.Response(200, json={"request_id": "req-tts", "audios": [base64.b64encode(REPLY_WAV).decode()]})


def uploaded_file(request: httpx.Request) -> bytes:
    """The bytes of the file part of a multipart speech-to-text request, exactly as sent."""
    body = request.read()
    boundary = request.headers["content-type"].split("boundary=")[1].encode()
    for part in body.split(b"--" + boundary):
        if b"filename=" in part:
            return part.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n", 1)[0]
    raise AssertionError("no file part in the request")


class FakeMessagesAPI:
    """A fake Anthropic Messages API: each POST /v1/messages is answered with the next step of a
    scenario script, in the API's wire format. Errors can be queued with ``fail_next``."""

    def __init__(self, scenario_id: str) -> None:
        self.script = ScriptedProvider(ALL_SCENARIOS_BY_ID[scenario_id].script())
        self.requests: list[httpx2.Request] = []
        self.bodies: list[dict] = []
        self.failures: list[httpx2.Response] = []
        self._ids = itertools.count(1)

    def fail_next(self, status: int, error_type: str) -> None:
        self.failures.append(httpx2.Response(status, json={"type": "error",
                                                           "error": {"type": error_type, "message": "fake failure"}}))

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/messages", request.url
        self.requests.append(request)
        body = json.loads(request.content)
        self.bodies.append(body)
        if self.failures:
            return self.failures.pop(0)
        try:
            answer = self.script.complete(ProviderRequest(system=body["system"][0]["text"], messages=body["messages"],
                                                          tools=body["tools"], max_tokens=body["max_tokens"]))
        except ProviderError as exc:          # the conversation left the script: a test bug, not a model error
            raise AssertionError(f"the fake model has no answer: {exc}") from None
        n = next(self._ids)
        return httpx2.Response(200, headers={"request-id": f"req_fake_{n:03d}"}, json={
            "id": f"msg_fake_{n:03d}", "type": "message", "role": "assistant", "model": body["model"],
            "content": answer.content, "stop_reason": answer.stop_reason, "stop_sequence": None,
            "usage": {"input_tokens": 1200, "output_tokens": 40, "cache_creation_input_tokens": 0,
                      "cache_read_input_tokens": 0}})


def real_anthropic(api: FakeMessagesAPI, settings: AgentSettings | None = None) -> AnthropicProvider:
    client = anthropic.Anthropic(api_key=FAKE_ANTHROPIC_KEY, base_url="https://fake-anthropic.test", max_retries=0,
                                 http_client=httpx2.Client(transport=httpx2.MockTransport(api)))
    return AnthropicProvider(settings or AgentSettings(), client=client)


@pytest.fixture(autouse=True)
def isolated_credentials(monkeypatch, tmp_path):
    """No real credential can be found, and any request the SDK might send fails on this machine."""
    for name in ("SARVAM_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE",
                 "ANTHROPIC_CONFIG_DIR", "MARICO_LIVE_MODE", "MARICO_API_PERSIST"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))          # no ~/.config/anthropic profile either
    monkeypatch.setenv("ANTHROPIC_BASE_URL", UNREACHABLE)


@pytest.fixture
def rig(scratch_settings, monkeypatch):
    opened: list[TestClient] = []

    def build(scenario_id: str | None, *stt, llm=True, live_stt=None, live_tts=None):
        monkeypatch.setenv("SARVAM_API_KEY", FAKE_SARVAM_KEY)
        sarvam = FakeSarvam(*stt, tts=tts_reply)
        messages = FakeMessagesAPI(scenario_id) if scenario_id else None
        voice = VoiceSettings()

        def sarvam_client() -> SarvamClient:
            return SarvamClient(voice, transport=httpx.MockTransport(sarvam), sleep=lambda _: None)

        manager = CallManager(
            scratch_settings, api=ApiSettings(live_enabled=True), voice=voice,
            live_llm_factory=(lambda: real_anthropic(messages)) if llm and messages else None,
            live_stt_factory=live_stt or (lambda: SarvamSpeechToText(voice, sarvam_client())),
            live_tts_factory=live_tts or (lambda: SarvamTextToSpeech(voice, sarvam_client())))
        client = TestClient(create_app(manager))
        client.__enter__()
        opened.append(client)
        return client, manager, sarvam, messages

    yield build
    for client in reversed(opened):
        client.__exit__(None, None, None)


def start_live(client: TestClient, retailer_id: str = "R039"):
    return client.post("/api/calls/start", json={"retailer_id": retailer_id, "mode": "LIVE"})


def speak(client: TestClient, call_id: str, recording: bytes, language: str = "Hindi"):
    return client.post(f"/api/calls/{call_id}/turn/audio", files={"audio": ("turn.wav", recording, "audio/wav")},
                       data={"language": language})


# --------------------------------------------------------------------------- the whole path


def test_a_live_voice_call_runs_end_to_end_through_the_real_adapters(rig, caplog):
    caplog.set_level(logging.INFO)
    turns = len(ALL_SCENARIOS_BY_ID["D01"].turns)
    client, manager, sarvam, messages = rig("D01", *(stt_ok(line("D01", n)) for n in range(1, turns + 1)))

    start = ok(start_live(client))
    assert start["blocked"] is False and start["opening_line"]
    assert base64.b64decode(start["audio"]["base64"]) == REPLY_WAV and start["audio"]["simulated"] is False
    providers = {p["role"]: p for p in start["state"]["providers"]}
    assert {r: p["label"] for r, p in providers.items()} == {"llm": "LIVE", "stt": "LIVE", "tts": "LIVE"}
    assert (providers["llm"]["provider"], providers["llm"]["model"]) == ("anthropic", "claude-opus-5-5")
    assert (providers["stt"]["model"], providers["tts"]["model"]) == ("saaras:v4", "bulbul:v3")
    call_id = start["call_id"]

    recordings = [noise(1.0, seed=100 + n) for n in range(1, turns + 1)]
    bodies = []
    for number, recording in enumerate(recordings, start=1):
        body = ok(speak(client, call_id, recording))
        bodies.append(body)
        # 1. the exact recording reached speech-to-text, with the documented fields
        stt_request = sarvam.stt_requests[number - 1]
        assert uploaded_file(stt_request) == recording
        assert form_fields(stt_request) == {"model": "saaras:v4", "mode": "transcribe", "language_code": "hi-IN"}
        # 2. the provider's transcript (not a script line chosen by the app) is the retailer's turn
        assert body["status"] == "OK" and body["channel"] == "voice"
        assert body["retailer_text"] == line("D01", number)
        assert body["transcription"]["provider"] == "sarvam" and body["transcription"]["simulated"] is False
        # 3. the model was asked with that transcript in the newest retailer turn
        assert f"<retailer_utterance>{line('D01', number)}</retailer_utterance>" in json.dumps(
            messages.bodies[-1]["messages"], ensure_ascii=False) or body["latency"]["llm_requests"] == 0
        # 4. the reply that was spoken is the reply that is shown, and the audio returned is the provider's
        tts_body = json.loads(sarvam.tts_requests[-1].content)
        assert tts_body["text"] == body["agent_text"] and tts_body["language_code"] == "hi-IN"
        assert tts_body["model"] == "bulbul:v3" and tts_body["output_audio_codec"] == "wav"
        assert base64.b64decode(body["audio"]["base64"]) == REPLY_WAV and body["audio"]["simulated"] is False

    # the deterministic services decided the facts: the quoted price comes from the tool result
    assert "20 पीस, ₹176 प्रति पीस = ₹3520" in bodies[2]["agent_text"]

    # every Messages API request was well formed and the history only ever grew (one session)
    assert messages.script.remaining == 0 and len(messages.bodies) >= turns
    for request, sent in zip(messages.requests, messages.bodies, strict=True):
        # SDK 2.18 sends an API key as a bearer token
        assert request.headers["authorization"] == f"Bearer {FAKE_ANTHROPIC_KEY}" and request.headers["anthropic-version"]
        assert sent["model"] == "claude-opus-5-5" and sent["cache_control"] == {"type": "ephemeral"}
        assert sent["output_config"] == {"effort": "low"} and sent["tool_choice"] == {"type": "auto"}
        assert sent["tools"] and all(tool["strict"] is bool(tool["input_schema"]["properties"])
                                     for tool in sent["tools"])
        assert sum(tool["strict"] for tool in sent["tools"]) <= MAX_STRICT_TOOLS      # API limit: more is a 400
        assert "thinking" not in sent and "temperature" not in sent
    for before, after in itertools.pairwise(messages.bodies):
        assert after["system"] == before["system"] and after["tools"] == before["tools"]
        assert after["messages"][:len(before["messages"])] == before["messages"]

    # the order was confirmed by the order service and stock was reserved in the database
    state = ok(client.get(f"/api/calls/{call_id}/state"))
    assert state["status"] == "ENDED" and state["conversation"]["outcome"] == "ORDER_CONFIRMED"
    order = state["current_order"]
    assert order["status"] == "CONFIRMED" and order["total_value_inr"] == 3520
    assert [(x["sku_id"], x["quantity_units"]) for x in order["lines"]] == [("P001", 20)]
    conn = sqlite3.connect(manager.demo_db)
    try:
        reserved = conn.execute(
            "SELECT COALESCE(SUM(r.quantity_units), 0) FROM inventory_reservations r "
            "JOIN retailers t ON t.distributor_id = r.distributor_id WHERE t.retailer_id = 'R039' AND r.sku_id = 'P001'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert reserved == 20

    # logs carry metadata only: no transcript, reply, audio or credential
    logged = caplog.text
    assert "speech provider=Sarvam speech-to-text" in logged and "llm response request_id=req_fake_" in logged
    for secret in (FAKE_ANTHROPIC_KEY, FAKE_SARVAM_KEY, line("D01", 1), bodies[0]["agent_text"],
                   base64.b64encode(REPLY_WAV).decode()[:40], base64.b64encode(recordings[0]).decode()[:40]):
        assert secret not in logged
    assert all(key not in json.dumps(b) for b in bodies for key in (FAKE_ANTHROPIC_KEY, FAKE_SARVAM_KEY))


# --------------------------------------------------------------------------- configuration and refusals


def test_a_live_call_is_refused_before_any_request_without_an_anthropic_credential(rig):
    client, _, sarvam, _ = rig(None, llm=False)          # the default model: the real Anthropic adapter
    health = ok(client.get("/health"))["modes"]["LIVE"]
    assert health["anthropic_credential_resolvable"] is False and health["providers"]["llm"]["ready"] is False
    body = fails(start_live(client), 503, "LLM_NOT_CONFIGURED")
    assert "ANTHROPIC_API_KEY" in body["message"] and body["details"] == {"fallback_mode": "SIMULATED"}
    assert sarvam.requests == []
    simulated = client.post("/api/calls/start", json={"retailer_id": "R039", "mode": "SIMULATED",
                                                      "scenario_id": "D01"})
    assert ok(simulated)["blocked"] is False                    # the simulated demo stays available


def test_a_broken_anthropic_profile_setting_is_a_clear_configuration_error(rig, monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(tmp_path / "missing"))   # the SDK raises on a missing profile
    client, _, sarvam, _ = rig(None, llm=False)
    body = fails(start_live(client), 503, "LLM_NOT_CONFIGURED")
    assert body["details"]["problem"].startswith("CredentialsError")
    assert ok(client.get("/health"))["modes"]["LIVE"]["anthropic_credential_resolvable"] is False
    assert sarvam.requests == []


def test_with_a_credential_the_default_live_model_is_the_anthropic_adapter(rig, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_ANTHROPIC_KEY)  # requests would go to UNREACHABLE, none is made
    client, _, sarvam, _ = rig(None, llm=False)
    assert ok(client.get("/health"))["modes"]["LIVE"]["providers"]["llm"]["ready"] is True
    start = ok(start_live(client))
    llm = next(p for p in start["state"]["providers"] if p["role"] == "llm")
    assert (llm["label"], llm["provider"], llm["model"]) == ("LIVE", "anthropic", "claude-opus-5-5")
    assert [r.url.path for r in sarvam.requests] == ["/text-to-speech"]   # the opening line only; no model call
    ok(client.post(f"/api/calls/{start['call_id']}/end"))


@pytest.mark.parametrize("role", ["stt", "tts"])
def test_live_mode_refuses_a_simulated_speech_provider(rig, role):
    scripted = {"live_stt": lambda: ScriptedSpeechToText(lambda: ("scripted line", None))} if role == "stt" \
        else {"live_tts": ScriptedTextToSpeech}
    client, _, sarvam, messages = rig("D01", **scripted)
    fails(start_live(client), 500, "SIMULATED_PROVIDER_IN_LIVE_MODE")
    assert messages.requests == [] and sarvam.requests == []


def test_a_do_not_call_retailer_gets_no_speech_or_model_request(rig):
    client, _, sarvam, messages = rig("T05")
    body = ok(start_live(client, "R001"))
    assert body["blocked"] is True and body["audio"] is None
    fails(speak(client, body["call_id"], noise(1.0)), 409, "CALL_BLOCKED")
    assert sarvam.requests == [] and messages.requests == []


# --------------------------------------------------------------------------- provider failures


def test_speech_to_text_failure_never_falls_back_to_a_scripted_transcript(rig):
    client, _, sarvam, messages = rig("D01", error(503), error(503), error(503))
    call_id = ok(start_live(client))["call_id"]
    failure = fails(speak(client, call_id, noise(1.0)), 502, "STT_SERVER_ERROR")
    assert failure["text_fallback"] is True and failure["details"]["attempts"] == 3
    state = ok(client.get(f"/api/calls/{call_id}/state"))
    assert [e["speaker"] for e in state["transcript"]] == ["agent"]       # the opening line only
    assert state["conversation"]["turns"] == 0 and messages.requests == []
    assert ok(client.post(f"/api/calls/{call_id}/turn/text", json={"text": line("D01", 1)}))["status"] == "OK"
    assert messages.requests                                                # the typed fallback reached the model


def test_a_model_error_changes_nothing_and_is_reported(rig):
    client, _, _, messages = rig("D01", stt_ok(line("D01", 1)))
    call_id = ok(start_live(client))["call_id"]
    messages.fail_next(500, "api_error")
    body = ok(speak(client, call_id, noise(1.0)))
    assert any("language model failed this turn" in n for n in body["notices"])
    assert body["state"]["current_order"] is None
    assert len(messages.requests) == 1
