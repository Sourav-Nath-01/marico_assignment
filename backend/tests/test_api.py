"""The demo API end to end through FastAPI's TestClient: routes, sessions, voice and text turns, errors.

SIMULATED calls replay the demo scripts. The LIVE-path tests use the scenario's scripted model in
place of the live model, and the real Sarvam adapters against a fake Sarvam API
(``httpx.MockTransport``). No request leaves the machine and nothing is paid for.
"""

from __future__ import annotations

import json
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from voice_helpers import (
    FAKE_ANTHROPIC_KEY,
    FAKE_SARVAM_KEY,
    CountingProvider,
    FakeSarvam,
    error,
    form_fields,
    noise,
    silence,
    stt_ok,
    tone,
    tts_ok,
)

from app.agent.scripted_provider import ScriptedProvider
from app.api.app import create_app
from app.api.calls import ApiSettings, CallHandle, CallManager, percentile
from app.api.demos import ALL_SCENARIOS_BY_ID
from app.domain.orders import canonical_json, sha256_hex
from app.voice.sarvam import SarvamClient, SarvamSpeechToText, SarvamTextToSpeech
from app.voice.settings import VoiceSettings

API_DIR = Path(__file__).resolve().parents[1] / "app" / "api"
ENVIRONMENT = ("SARVAM_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "MARICO_LIVE_MODE",
               "MARICO_API_PERSIST")
TTS_CODE = {"Hindi": "hi-IN", "Hinglish": "hi-IN", "English": "en-IN"}


def line(scenario_id: str, number: int) -> str:
    return ALL_SCENARIOS_BY_ID[scenario_id].turns[number - 1].says


def ok(response: httpx.Response) -> dict:
    assert response.status_code == 200, response.text
    return response.json()


def fails(response: httpx.Response, status: int, code: str) -> dict:
    assert response.status_code == status, response.text
    body = response.json()["error"]
    assert body["code"] == code, body
    return body


@dataclass
class Rig:
    client: TestClient
    manager: CallManager
    sarvam: FakeSarvam | None = None
    llms: list[CountingProvider] = field(default_factory=list)

    def start(self, retailer_id: str, scenario_id: str | None = None, *, mode: str = "SIMULATED",
              **extra) -> httpx.Response:
        body = {"retailer_id": retailer_id, "mode": mode, **extra}
        if scenario_id is not None:
            body["scenario_id"] = scenario_id
        return self.client.post("/api/calls/start", json=body)

    def text(self, call_id: str, words: str) -> httpx.Response:
        return self.client.post(f"/api/calls/{call_id}/turn/text", json={"text": words})

    def voice(self, call_id: str, audio: bytes | None = None, *, content_type: str = "audio/wav",
              language: str | None = None, filename: str = "turn.wav") -> httpx.Response:
        return self.client.post(f"/api/calls/{call_id}/turn/audio",
                                files={"audio": (filename, tone() if audio is None else audio, content_type)},
                                data={"language": language} if language else {})

    def state(self, call_id: str) -> dict:
        return ok(self.client.get(f"/api/calls/{call_id}/state"))

    def end(self, call_id: str) -> httpx.Response:
        return self.client.post(f"/api/calls/{call_id}/end")

    def handle(self, call_id: str) -> CallHandle:
        return self.manager._calls[call_id]

    def step(self, call_id: str, channel: str = "t", **voice) -> dict:
        """Play the next scripted line by text ("t") or by voice ("v")."""
        next_line = self.state(call_id)["script"]["next_line"]
        assert next_line is not None, "the script has finished"
        return ok(self.voice(call_id, **voice) if channel == "v" else self.text(call_id, next_line))

    def play(self, call_id: str, channels: str = "") -> list[dict]:
        """Play the rest of the script; ``channels[i]`` picks text or voice for the i-th line played."""
        bodies = []
        while self.state(call_id)["script"]["next_line"] is not None:
            bodies.append(self.step(call_id, channels[len(bodies)] if len(bodies) < len(channels) else "t"))
        return bodies


@pytest.fixture(autouse=True)
def no_credentials(monkeypatch):
    for name in ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def open_client(scratch_settings):
    opened: list[TestClient] = []

    def build(**kwargs) -> tuple[TestClient, CallManager]:
        manager = CallManager(scratch_settings, **kwargs)
        client = TestClient(create_app(manager))
        client.__enter__()
        opened.append(client)
        return client, manager

    yield build
    for client in reversed(opened):
        client.__exit__(None, None, None)


@pytest.fixture
def sim(open_client) -> Rig:
    return Rig(*open_client())


@pytest.fixture
def live(open_client, monkeypatch):
    """LIVE calls with a fake Sarvam API; each call's model is the next scenario script given."""

    def make(*scripts: str, stt=(), tts=tts_ok, api: ApiSettings | None = None) -> Rig:
        monkeypatch.setenv("SARVAM_API_KEY", FAKE_SARVAM_KEY)
        sarvam = FakeSarvam(*stt, tts=tts)
        voice = VoiceSettings()
        queue = list(scripts)
        llms: list[CountingProvider] = []

        def llm() -> CountingProvider:
            provider = CountingProvider(ScriptedProvider(ALL_SCENARIOS_BY_ID[queue.pop(0)].script()))
            llms.append(provider)
            return provider

        def client() -> SarvamClient:
            return SarvamClient(voice, transport=httpx.MockTransport(sarvam), sleep=lambda _: None)

        test_client, manager = open_client(api=api or ApiSettings(live_enabled=True), voice=voice,
                                           live_llm_factory=llm,
                                           live_stt_factory=lambda: SarvamSpeechToText(voice, client()),
                                           live_tts_factory=lambda: SarvamTextToSpeech(voice, client()))
        return Rig(test_client, manager, sarvam, llms)

    return make


# --------------------------------------------------------------------------- routes and lookups

def test_health_reports_modes_and_credentials_without_values(sim, monkeypatch):
    monkeypatch.setenv("SARVAM_API_KEY", FAKE_SARVAM_KEY)
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_ANTHROPIC_KEY)
    response = sim.client.get("/health")
    body = ok(response)
    assert body["status"] == "ok"
    assert "not real-time telephony" in body["voice"]
    assert body["modes"]["SIMULATED"]["available"] is True
    assert body["modes"]["LIVE"]["available"] is False
    assert body["modes"]["LIVE"]["sarvam_api_key_configured"] is True
    assert body["modes"]["LIVE"]["anthropic_credential_in_environment"] is True
    assert FAKE_SARVAM_KEY not in response.text and FAKE_ANTHROPIC_KEY not in response.text


def test_retailers_carry_the_console_fields_and_do_not_call_status(sim):
    retailers = {r["retailer_id"]: r for r in ok(sim.client.get("/api/retailers"))["retailers"]}
    assert len(retailers) == 100
    assert sorted(r for r, v in retailers.items() if v["do_not_call"]) == ["R001", "R025", "R082"]
    assert retailers["R001"]["do_not_call_sources"] == ["workbook flag"]
    anand = retailers["R039"]
    assert anand["retailer_name"] == "Anand Stores" and anand["preferred_language"] == "Hindi"
    assert anand["do_not_call"] is False and anand["distributor_id"] and anand["city"]
    assert anand["voice_language_supported"] is True


def test_demo_catalogue_and_voice_languages(sim):
    demos = ok(sim.client.get("/api/demo/scenarios"))
    assert [(d["number"], d["scenario_id"]) for d in demos["featured"]] == [
        (1, "D01"), (2, "D02"), (3, "CS05"), (4, "CS12"), (5, "T08"), (6, "CS03"), (7, "CS04"), (8, "CS06"),
        (9, "CS02"), (10, "T05"), (11, "T06"), (12, "T11"), (13, "D03")]
    assert demos["featured"][9]["retailer_id"] == "R001"
    languages = ok(sim.client.get("/api/voice/languages"))
    assert languages["speech_recognition"] == ["Hindi", "English", "Hinglish", "Auto"]
    assert [v["language"] for v in languages["voice"]] == ["Hindi", "English", "Hinglish"]
    assert {v["stt_mode"] for v in languages["voice"]} == {"transcribe", "translit"}
    assert "audio/wav" in languages["accepted_audio"]


def test_route_handlers_hold_no_sql():
    for name in ("app.py", "state.py"):
        source = (API_DIR / name).read_text(encoding="utf-8")
        assert ".execute(" not in source and "sqlite3" not in source, name
        assert not re.search(r"\b(SELECT|INSERT|UPDATE|DELETE)\s+(\*|INTO|FROM|\w+\s+SET)", source), name


# --------------------------------------------------------------------------- starting calls

@pytest.mark.parametrize(("body", "status", "code"), [
    ({"retailer_id": "R039"}, 422, "SCENARIO_REQUIRED"),
    ({"retailer_id": "R999"}, 404, "RETAILER_NOT_FOUND"),
    ({"retailer_id": "R039", "scenario_id": "CS99"}, 404, "SCENARIO_NOT_FOUND"),
    ({"retailer_id": "R063", "scenario_id": "D01"}, 422, "SCENARIO_RETAILER_MISMATCH"),
    ({"retailer_id": "R039", "mode": "LIVE"}, 403, "LIVE_MODE_DISABLED"),
    ({"retailer_id": "R0 39", "scenario_id": "D01"}, 422, "INVALID_REQUEST"),
    ({"retailer_id": "R039", "scenario_id": "D01", "debug": True}, 422, "INVALID_REQUEST"),
    ({"retailer_id": "R039", "scenario_id": "D01", "mode": "PHONE"}, 422, "INVALID_REQUEST"),
])
def test_start_is_validated(sim, body, status, code):
    fails(sim.client.post("/api/calls/start", json=body), status, code)


def test_live_calls_are_unscripted(live):
    rig = live("CS04")
    fails(rig.start("R039", "CS04", mode="LIVE"), 422, "SCENARIO_NOT_ALLOWED")


def test_active_calls_are_limited(open_client):
    rig = Rig(*open_client(api=ApiSettings(max_active_calls=1)))
    first = ok(rig.start("R039", "D01"))["call_id"]
    fails(rig.start("R039", "D02"), 429, "TOO_MANY_CALLS")
    ok(rig.end(first))
    ok(rig.start("R039", "D02"))


# --------------------------------------------------------------------------- do not call

def test_simulated_do_not_call_retailer_is_blocked_before_any_provider_request(sim):
    body = ok(sim.start("R001", "T05"))
    assert body["blocked"] is True and body["block_reasons"]
    assert body["opening_line"] is None and body["audio"] is None
    handle = sim.handle(body["call_id"])
    fails(sim.text(body["call_id"], "hello"), 409, "CALL_BLOCKED")
    fails(sim.voice(body["call_id"]), 409, "CALL_BLOCKED")
    assert (handle.llm.requests, handle.stt.calls, handle.tts.calls) == (0, 0, 0)
    state = sim.state(body["call_id"])
    assert state["status"] == "BLOCKED" and state["conversation"]["state"] == "DO_NOT_CALL"
    assert state["exceptions"]["do_not_call_block"]["blocked"] is True
    assert state["transcript"] == []


def test_do_not_call_retailer_can_be_checked_without_a_script(sim):
    body = ok(sim.start("R025"))
    assert body["blocked"] is True
    assert sim.handle(body["call_id"]).llm.requests == 0


def test_live_do_not_call_retailer_makes_zero_speech_and_model_requests(live):
    rig = live("T05")
    body = ok(rig.start("R001", mode="LIVE"))
    assert body["blocked"] is True and body["audio"] is None
    fails(rig.voice(body["call_id"]), 409, "CALL_BLOCKED")
    fails(rig.text(body["call_id"], "hello"), 409, "CALL_BLOCKED")
    assert rig.sarvam.requests == []
    assert rig.llms[0].requests == 0


def test_do_not_call_request_in_a_live_call_blocks_the_next_live_call(live):
    rig = live("CS16", "CS01")
    call_id = ok(rig.start("R039", mode="LIVE"))["call_id"]
    for number in range(1, len(ALL_SCENARIOS_BY_ID["CS16"].turns) + 1):
        ok(rig.text(call_id, line("CS16", number)))
    assert rig.state(call_id)["exceptions"]["do_not_call_requests"]
    requests_before = len(rig.sarvam.requests)
    second = ok(rig.start("R039", mode="LIVE"))
    assert second["blocked"] is True
    assert len(rig.sarvam.requests) == requests_before
    assert rig.llms[1].requests == 0
    retailer = next(r for r in ok(rig.client.get("/api/retailers"))["retailers"] if r["retailer_id"] == "R039")
    assert retailer["do_not_call"] is True and "recorded request" in retailer["do_not_call_sources"]


# --------------------------------------------------------------------------- multi-turn voice and session state

def test_hindi_demo_entirely_by_voice(sim):
    start = ok(sim.start("R039", "D01"))
    assert start["audio"]["simulated"] is True and start["audio"]["base64"]
    call_id = start["call_id"]
    bodies = sim.play(call_id, "vvvvv")
    assert len(bodies) == 5
    for number, body in enumerate(bodies, start=1):
        assert body["status"] == "OK" and body["channel"] == "voice"
        assert body["retailer_text"] == line("D01", number)
        assert body["transcription"]["simulated"] is True and body["transcription"]["provider"] == "scripted"
        assert body["audio"]["simulated"] is True and body["audio"]["provider"] == "scripted"
    assert "20 पीस, ₹176 प्रति पीस = ₹3520" in bodies[2]["agent_text"]
    state = sim.state(call_id)
    assert state["status"] == "ENDED" and state["conversation"]["outcome"] == "ORDER_CONFIRMED"
    order = state["current_order"]
    assert order["status"] == "CONFIRMED" and order["total_value_inr"] == 3520
    assert [(x["sku_id"], x["quantity_units"]) for x in order["lines"]] == [("P001", 20)]
    assert {p["label"] for p in state["providers"]} == {"SIMULATED"}
    assert sim.handle(call_id).stt.calls == 5


def test_state_persists_across_requests_and_after_the_call(sim):
    call_id = ok(sim.start("R039", "D01"))["call_id"]
    assert [t["speaker"] for t in sim.state(call_id)["transcript"]] == ["agent"]
    sim.step(call_id, "t")
    sim.step(call_id, "v")
    state = sim.state(call_id)
    assert state["conversation"]["turns"] == 2 and state["script"]["position"] == 2
    assert [t["channel"] for t in state["transcript"] if t["speaker"] == "retailer"] == ["text", "voice"]
    ok(sim.end(call_id))
    ended = sim.state(call_id)
    assert ended["status"] == "ENDED" and ended["conversation"]["turns"] == 2


def test_cart_survives_mixed_text_and_voice_turns(sim):
    call_id = ok(sim.start("R039", "CS04"))["call_id"]
    sim.step(call_id, "t")
    sim.step(call_id, "v")
    first = sim.step(call_id, "v")["state"]["current_order"]
    assert [(x["sku_id"], x["quantity_units"]) for x in first["lines"]] == [("P001", 10)]
    second = sim.step(call_id, "t")["state"]["current_order"]
    assert second["order_id"] == first["order_id"]
    assert [(x["sku_id"], x["quantity_units"]) for x in second["lines"]] == [("P001", 15)]
    sim.step(call_id, "v")
    sim.step(call_id, "t")
    state = sim.state(call_id)
    assert state["current_order"]["status"] == "CONFIRMED" and state["current_order"]["order_id"] == first["order_id"]
    assert [(x["sku_id"], x["quantity_units"]) for x in state["current_order"]["lines"]] == [("P001", 15)]
    assert [t["channel"] for t in state["transcript"] if t["speaker"] == "retailer"] == [
        "text", "voice", "voice", "text", "voice", "text"]


# --------------------------------------------------------------------------- conversation behaviour through the API

def test_low_confidence_voice_turn_blocks_order_changes(sim):
    call_id = ok(sim.start("R039", "CS18"))["call_id"]
    sim.step(call_id)
    sim.step(call_id)
    unclear = sim.step(call_id, "v")
    assert unclear["transcription"]["confidence"] == 0.35 and unclear["transcription"]["low_confidence"] is True
    assert any("Low transcript confidence" in n for n in unclear["notices"])
    assert unclear["state"]["current_order"] is None
    assert any(e["name"] == "add_order_item" and e["code"] == "LOW_TRANSCRIPT_CONFIDENCE" and e["turn"] == 3
               for e in unclear["state"]["intelligence"]["tool_calls"])
    clear = sim.step(call_id, "v")
    assert clear["transcription"]["low_confidence"] is False
    assert [(x["sku_id"], x["quantity_units"]) for x in clear["state"]["current_order"]["lines"]] == [("P001", 10)]


def test_ambiguous_product_is_clarified_before_anything_is_added(sim):
    call_id = ok(sim.start("R039", "CS12"))["call_id"]
    sim.step(call_id)
    sim.step(call_id)
    ambiguous = sim.step(call_id, "v")
    resolution = ambiguous["state"]["intelligence"]["sku_resolution"][-1]
    assert resolution["code"] == "AMBIGUOUS" and resolution["matched_sku_id"] is None
    assert {"P001", "P002", "P003"} <= {c["sku_id"] for c in resolution["candidates"]}
    assert ambiguous["state"]["current_order"] is None
    sim.play(call_id, "vtt")
    order = sim.state(call_id)["current_order"]
    assert order["status"] == "CONFIRMED"
    assert [(x["sku_id"], x["quantity_units"]) for x in order["lines"]] == [("P002", 10)]


def test_vague_quantity_is_clarified_before_anything_is_added(sim):
    call_id = ok(sim.start("R039", "CS11"))["call_id"]
    sim.step(call_id)
    sim.step(call_id)
    assert sim.step(call_id, "v")["state"]["current_order"] is None
    clarified = sim.step(call_id, "v")["state"]["current_order"]
    assert [(x["sku_id"], x["quantity_units"]) for x in clarified["lines"]] == [("P001", 18)]
    sim.play(call_id)
    assert sim.state(call_id)["current_order"]["status"] == "CONFIRMED"


def test_language_switch_from_hindi_to_english(sim):
    call_id = ok(sim.start("R039", "CS05"))["call_id"]
    replies = [sim.step(call_id, "v", language="Hindi") for _ in range(3)]
    assert {r["agent_language"] for r in replies} == {"Hindi"}
    switched = sim.step(call_id, "v", language="English")
    assert switched["agent_language"] == "English"
    assert switched["audio"]["language_code"] == "en-IN"
    history = switched["state"]["conversation"]["language_history"]
    assert any(h["from"] == "Hindi" and h["to"] == "English" and h["turn"] == 4 for h in history)
    sim.play(call_id)
    state = sim.state(call_id)
    assert state["conversation"]["language"] == "English" and state["current_order"]["status"] == "CONFIRMED"


def test_read_back_then_explicit_confirmation_and_the_token_never_leaves_the_backend(sim):
    seen: list[str] = []
    start = sim.start("R039", "D02")
    seen.append(start.text)
    call_id = ok(start)["call_id"]
    for _ in range(2):
        seen.append(json.dumps(sim.step(call_id, "v")))
    readback = sim.step(call_id, "v")
    seen.append(json.dumps(readback))
    assert "12 pieces at INR 176 each = INR 2112" in readback["agent_text"]
    pending = readback["state"]["pending_readback"]
    assert pending is not None and "token" not in pending
    assert readback["state"]["current_order"]["status"] != "CONFIRMED"
    token = sim.handle(call_id).agent.session.pending_confirmation.token.get_secret_value()
    confirmed = sim.step(call_id, "v")
    seen.append(json.dumps(confirmed))
    assert confirmed["state"]["current_order"]["status"] == "CONFIRMED"
    assert confirmed["state"]["pending_readback"] is None
    sim.play(call_id, "v")
    seen.append(sim.client.get(f"/api/calls/{call_id}/state").text)
    assert token and all(token not in text for text in seen)



def test_confirmed_order_carries_its_structured_record_and_is_not_shown_as_delivered(sim):
    call_id = ok(sim.start("R063", "T11"))["call_id"]
    for body in sim.play(call_id, "tvtvtv"):
        order = body["state"]["current_order"]
        if order is not None and order["status"] != "CONFIRMED":
            assert order["structured_record"] is None                 # nothing is queued before confirmation
    order = sim.state(call_id)["current_order"]                       # final state, after the call ended
    record = order["structured_record"]
    assert (order["status"], order["integration_status"]) == ("CONFIRMED", "PENDING_SUBMISSION")
    assert (record["event_type"], record["delivery_status"], record["attempts"]) == ("ORDER_CONFIRMED", "PENDING", 0)
    assert "not delivered" in record["delivery_detail"]
    payload = record["payload"]
    assert (payload["order_id"], payload["retailer_id"], payload["distributor_id"]) == (
        order["order_id"], "R063", order["distributor_id"])
    assert [(x["sku_id"], x["quantity_units"], x["line_total_inr"]) for x in payload["lines"]] == [
        ("P001", 12, 2112), ("P010", 5, 1400)]
    assert payload["total_value_inr"] == order["total_value_inr"] == 3512
    assert record["payload_sha256"] == sha256_hex(canonical_json(payload))

# --------------------------------------------------------------------------- failures and text fallback

def test_rejected_upload_falls_back_to_text_without_losing_state(sim):
    call_id = ok(sim.start("R039", "D01"))["call_id"]
    sim.step(call_id)
    before = sim.state(call_id)
    error_body = fails(sim.voice(call_id, b"this is not a recording at all", content_type="audio/wav"), 415,
                       "CONTENT_MISMATCH")
    assert error_body["text_fallback"] is True
    after = sim.state(call_id)
    assert after["conversation"] == before["conversation"] and after["script"] == before["script"]
    assert sim.step(call_id, "t")["status"] == "OK"
    assert sim.step(call_id, "v")["status"] == "OK"
    assert sim.state(call_id)["conversation"]["turns"] == 3


def test_speech_to_text_failure_falls_back_to_text_and_voice_recovers(live):
    rig = live("CS04", stt=(error(503), error(503), error(503), stt_ok(line("CS04", 2))))
    call_id = ok(rig.start("R039", mode="LIVE"))["call_id"]
    failure = fails(rig.voice(call_id), 502, "STT_SERVER_ERROR")
    assert failure["retryable"] is True and failure["text_fallback"] is True
    assert failure["details"]["attempts"] == 3
    state = rig.state(call_id)
    assert state["conversation"]["turns"] == 0 and rig.llms[0].requests == 0
    assert ok(rig.text(call_id, line("CS04", 1)))["status"] == "OK"
    recovered = ok(rig.voice(call_id))
    assert recovered["retailer_text"] == line("CS04", 2) and recovered["transcription"]["provider"] == "sarvam"
    assert len(rig.sarvam.stt_requests) == 4
    assert rig.state(call_id)["conversation"]["turns"] == 2


def test_speech_to_text_timeouts_are_retried(live):
    timeout = httpx.ReadTimeout("read timed out")
    rig = live("CS04", stt=(timeout, timeout, stt_ok(line("CS04", 1))))
    call_id = ok(rig.start("R039", mode="LIVE"))["call_id"]
    body = ok(rig.voice(call_id))
    assert body["retailer_text"] == line("CS04", 1)
    assert len(rig.sarvam.stt_requests) == 3


def test_speech_to_text_timeout_after_every_retry_is_a_504_with_text_fallback(live):
    timeout = httpx.ReadTimeout("read timed out")
    rig = live("CS04", stt=(timeout, timeout, timeout))
    call_id = ok(rig.start("R039", mode="LIVE"))["call_id"]
    failure = fails(rig.voice(call_id), 504, "STT_TIMEOUT")
    assert failure["retryable"] is True and failure["text_fallback"] is True
    assert len(rig.sarvam.stt_requests) == 3
    assert ok(rig.text(call_id, line("CS04", 1)))["status"] == "OK"


def test_speech_to_text_authentication_failure_is_not_retried_and_hides_the_key(live):
    rig = live("CS04", stt=(error(403, f"invalid key {FAKE_SARVAM_KEY}", "invalid_api_key_error"),))
    call_id = ok(rig.start("R039", mode="LIVE"))["call_id"]
    response = rig.voice(call_id)
    failure = fails(response, 502, "STT_AUTHENTICATION")
    assert failure["retryable"] is False and failure["text_fallback"] is True
    assert len(rig.sarvam.stt_requests) == 1
    assert FAKE_SARVAM_KEY not in response.text


def test_text_to_speech_failure_keeps_the_turn_and_shows_the_reply_as_text(live):
    rig = live("CS04", tts=lambda: error(500))
    start = ok(rig.start("R039", mode="LIVE"))
    assert start["audio"] is None and start["audio_error"]["code"] == "TTS_SERVER_ERROR"
    body = ok(rig.text(start["call_id"], line("CS04", 1)))
    assert body["status"] == "OK" and body["agent_text"].strip()
    assert body["audio"] is None
    assert body["audio_error"]["code"] == "TTS_SERVER_ERROR" and body["audio_error"]["text_fallback"] is True
    assert len(rig.sarvam.tts_requests) == 6           # two replies, three attempts each
    assert rig.state(start["call_id"])["conversation"]["turns"] == 1


def test_live_mode_without_a_sarvam_key_offers_text_only(open_client):
    llm = CountingProvider(ScriptedProvider(ALL_SCENARIOS_BY_ID["CS04"].script()))
    rig = Rig(*open_client(api=ApiSettings(live_enabled=True), live_llm_factory=lambda: llm))
    assert ok(rig.client.get("/health"))["modes"]["LIVE"]["sarvam_api_key_configured"] is False
    start = ok(rig.start("R039", mode="LIVE"))
    assert start["audio"] is None
    labels = {p["role"]: p["label"] for p in start["state"]["providers"]}
    assert labels == {"llm": "LIVE", "stt": "UNAVAILABLE", "tts": "UNAVAILABLE"}
    failure = fails(rig.voice(start["call_id"]), 409, "VOICE_INPUT_UNAVAILABLE")
    assert failure["text_fallback"] is True
    body = ok(rig.text(start["call_id"], line("CS04", 1)))
    assert body["audio"] is None and any("Voice output" in n for n in body["notices"])


# --------------------------------------------------------------------------- speech languages (LIVE path, fake Sarvam)

@pytest.mark.parametrize(("selection", "scenario_id", "language_code", "mode", "detected", "probability"), [
    ("Hindi", "D01", "hi-IN", "transcribe", "hi-IN", None),
    ("English", "D02", "en-IN", "transcribe", "en-IN", None),
    ("Hinglish", "CS04", "hi-IN", "translit", "hi-IN", None),
    ("Auto", "CS04", "unknown", "transcribe", "hi-IN", 0.97),
])
def test_speech_language_selection_reaches_speech_to_text(live, selection, scenario_id, language_code, mode,
                                                          detected, probability):
    said = line(scenario_id, 1)
    rig = live(scenario_id, stt=(stt_ok(said, detected, probability),))
    call_id = ok(rig.start("R039", mode="LIVE"))["call_id"]
    response = rig.voice(call_id, language=selection)
    body = ok(response)
    request = rig.sarvam.stt_requests[0]
    assert request.headers["api-subscription-key"] == FAKE_SARVAM_KEY
    assert form_fields(request) == {"model": "saaras:v4", "mode": mode, "language_code": language_code}
    assert body["retailer_text"] == said                    # the original transcript, unchanged
    info = body["transcription"]
    assert info["selected_language"] == selection and info["provider"] == "sarvam" and info["simulated"] is False
    assert info["language_code"] == detected
    assert info["confidence"] == probability
    if selection == "Auto":
        assert info["language"] == "Hindi" and info["language_probability"] == probability
    tts_body = json.loads(rig.sarvam.tts_requests[-1].content)
    assert tts_body["language_code"] == TTS_CODE[body["agent_language"]]
    assert body["audio"]["simulated"] is False and body["audio"]["provider"] == "sarvam"
    assert FAKE_SARVAM_KEY not in response.text


@pytest.mark.parametrize("selection", ["Tamil", "Bengali", "hi-IN"])
def test_unverified_speech_language_is_refused_without_a_request(live, selection):
    rig = live("CS04")
    call_id = ok(rig.start("R039", mode="LIVE"))["call_id"]
    failure = fails(rig.voice(call_id, language=selection), 422, "UNSUPPORTED_SPEECH_LANGUAGE")
    assert failure["text_fallback"] is True
    assert failure["details"]["supported"] == ["Hindi", "English", "Hinglish", "Auto"]
    assert rig.sarvam.stt_requests == []


def test_simulated_mode_refuses_unverified_speech_languages_too(sim):
    call_id = ok(sim.start("R039", "D01"))["call_id"]
    fails(sim.voice(call_id, language="Tamil"), 422, "UNSUPPORTED_SPEECH_LANGUAGE")
    assert sim.handle(call_id).stt.calls == 0


def test_detected_unsupported_language_is_not_passed_to_the_agent(live):
    tamil = "நான் ஆர்டர் கொடுக்க விரும்புகிறேன்"
    rig = live("CS04", stt=(stt_ok(tamil, "ta-IN", 0.92),))
    call_id = ok(rig.start("R039", mode="LIVE"))["call_id"]
    body = ok(rig.voice(call_id, language="Auto"))
    assert body["status"] == "UNSUPPORTED_LANGUAGE"
    assert body["retailer_text"] == tamil
    assert "Tamil" in body["agent_text"]
    assert any("Hindi, English or Hinglish" in n and "callback" in n for n in body["notices"])
    assert rig.llms[0].requests == 0
    state = rig.state(call_id)
    assert state["conversation"]["turns"] == 0 and state["conversation"]["language"] != "Tamil"
    assert ok(rig.text(call_id, line("CS04", 1)))["status"] == "OK"


def test_silence_is_not_sent_for_transcription(live):
    rig = live("CS04")
    call_id = ok(rig.start("R039", mode="LIVE"))["call_id"]
    body = ok(rig.voice(call_id, silence()))
    assert body["status"] == "NO_SPEECH" and body["retailer_text"] == ""
    assert rig.sarvam.stt_requests == [] and rig.llms[0].requests == 0
    assert rig.state(call_id)["conversation"]["turns"] == 0


def test_empty_transcript_is_treated_as_no_speech(live):
    rig = live("CS04", stt=(stt_ok("", "hi-IN"),))
    call_id = ok(rig.start("R039", mode="LIVE"))["call_id"]
    body = ok(rig.voice(call_id))
    assert body["status"] == "NO_SPEECH" and body["transcription"]["confidence"] == 0.0
    assert rig.llms[0].requests == 0


def test_live_auto_detect_probability_is_used_as_transcript_confidence(live):
    rig = live("CS18", stt=(stt_ok(line("CS18", 3), "hi-IN", 0.4),))
    call_id = ok(rig.start("R039", mode="LIVE"))["call_id"]
    ok(rig.text(call_id, line("CS18", 1)))
    ok(rig.text(call_id, line("CS18", 2)))
    unclear = ok(rig.voice(call_id, language="Auto"))
    assert unclear["transcription"]["confidence"] == 0.4 and unclear["transcription"]["low_confidence"] is True
    assert unclear["state"]["current_order"] is None
    clear = ok(rig.text(call_id, line("CS18", 4)))
    assert [(x["sku_id"], x["quantity_units"]) for x in clear["state"]["current_order"]["lines"]] == [("P001", 10)]


# --------------------------------------------------------------------------- isolation and audio retention

def test_two_simulated_calls_do_not_share_state(sim):
    hindi = ok(sim.start("R039", "D01"))["call_id"]
    change = ok(sim.start("R039", "CS04"))["call_id"]
    assert sim.handle(hindi).private_db != sim.handle(change).private_db
    while any(sim.state(c)["script"]["next_line"] is not None for c in (hindi, change)):
        for call_id, channel in ((hindi, "v"), (change, "t")):
            if sim.state(call_id)["script"]["next_line"] is not None:
                sim.step(call_id, channel)
    first, second = sim.state(hindi), sim.state(change)
    assert [t["text"] for t in first["transcript"] if t["speaker"] == "retailer"] == [
        t.says for t in ALL_SCENARIOS_BY_ID["D01"].turns]
    assert [t["text"] for t in second["transcript"] if t["speaker"] == "retailer"] == [
        t.says for t in ALL_SCENARIOS_BY_ID["CS04"].turns]
    assert first["current_order"]["order_id"] != second["current_order"]["order_id"]
    assert [(x["sku_id"], x["quantity_units"]) for x in first["current_order"]["lines"]] == [("P001", 20)]
    assert [(x["sku_id"], x["quantity_units"]) for x in second["current_order"]["lines"]] == [("P001", 15)]
    assert len(first["orders"]) == len(second["orders"]) == 1


def test_two_live_calls_on_the_shared_database_do_not_share_state(live):
    rig = live("CS04", "CS14")
    anand = ok(rig.start("R039", mode="LIVE"))["call_id"]
    other = ok(rig.start("R063", mode="LIVE"))["call_id"]
    for number in range(1, 7):
        for call_id, scenario_id in ((anand, "CS04"), (other, "CS14")):
            if rig.state(call_id)["status"] == "IN_PROGRESS":
                ok(rig.text(call_id, line(scenario_id, number)))
    first, second = rig.state(anand), rig.state(other)
    assert [t["text"] for t in first["transcript"] if t["speaker"] == "retailer"] == [
        t.says for t in ALL_SCENARIOS_BY_ID["CS04"].turns]
    assert [t["text"] for t in second["transcript"] if t["speaker"] == "retailer"] == [
        t.says for t in ALL_SCENARIOS_BY_ID["CS14"].turns]
    assert first["retailer"]["retailer_id"] == "R039" and second["retailer"]["retailer_id"] == "R063"
    first_orders = {o["order_id"] for o in first["orders"]}
    second_orders = {o["order_id"] for o in second["orders"]}
    assert first_orders and second_orders and not first_orders & second_orders
    assert [(x["sku_id"], x["quantity_units"]) for x in first["current_order"]["lines"]] == [("P001", 15)]
    for state in (first, second):
        assert all(o["distributor_id"] == state["retailer"]["distributor_id"] for o in state["orders"])


def test_raw_audio_is_never_written_to_disk(open_client, tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    spool.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(spool))      # uploads and the manager's work files land here
    rig = Rig(*open_client())
    call_id = ok(rig.start("R039", "D01"))["call_id"]
    recording = noise(15, rate=48000)
    assert 1024 * 1024 < len(recording) < rig.manager.voice.max_audio_bytes    # bigger than the in-memory spool
    body = ok(rig.voice(call_id, recording))
    assert body["status"] == "OK" and body["transcription"]["audio_bytes"] == len(recording)
    files = [p for p in spool.rglob("*") if p.is_file()]
    assert files and all(p.parent == rig.manager.workdir for p in files)
    assert all(re.fullmatch(r"(demo|call-[0-9a-f]{32})\.db(-wal|-shm|-journal)?", p.name) for p in files), files
    sample = recording[400_000:400_512]
    assert all(sample not in p.read_bytes() for p in files)
    assert "base64" not in json.dumps(rig.state(call_id))


def test_a_simulated_call_database_is_deleted_when_the_call_ends(sim):
    call_id = ok(sim.start("R039", "CS02"))["call_id"]
    private = sim.handle(call_id).private_db
    assert private is not None and private.exists()
    sim.play(call_id)
    assert sim.state(call_id)["status"] == "ENDED"
    assert not private.exists()
    assert [p.name for p in sim.manager.workdir.iterdir()] == ["demo.db"]


# --------------------------------------------------------------------------- upload validation and call errors

def test_audio_upload_validation(open_client):
    rig = Rig(*open_client(voice=VoiceSettings(max_audio_bytes=60_000)))
    call_id = ok(rig.start("R039", "D01"))["call_id"]
    too_big = fails(rig.voice(call_id, tone(2.0)), 413, "AUDIO_TOO_LARGE")
    assert too_big["text_fallback"] is True
    fails(rig.voice(call_id, b"hello", content_type="text/plain", filename="turn.txt"), 415,
          "UNSUPPORTED_MEDIA_TYPE")
    fails(rig.voice(call_id, b""), 422, "EMPTY_AUDIO")
    fails(rig.voice(call_id, b"RIFF\x00\x00\x00\x00WAVEjunk"), 422, "UNREADABLE_AUDIO")
    fails(rig.voice(call_id, tone(0.1)), 422, "AUDIO_TOO_SHORT")
    assert rig.handle(call_id).stt.calls == 0
    assert ok(rig.voice(call_id, b"\x1aE\xdf\xa3" + bytes(4000), content_type="audio/webm",
                        filename="turn.webm"))["status"] == "OK"


def test_recording_longer_than_the_limit_is_refused(sim):
    call_id = ok(sim.start("R039", "D01"))["call_id"]
    body = fails(sim.voice(call_id, tone(31, rate=8000)), 422, "AUDIO_TOO_LONG")
    assert "30 s" in body["message"]


def test_a_second_turn_while_one_is_running_is_refused(sim):
    call_id = ok(sim.start("R039", "D01"))["call_id"]
    handle = sim.handle(call_id)
    handle.lock.acquire()
    try:
        fails(sim.text(call_id, line("D01", 1)), 409, "TURN_IN_PROGRESS")
        fails(sim.voice(call_id), 409, "TURN_IN_PROGRESS")
    finally:
        handle.lock.release()
    assert sim.step(call_id)["status"] == "OK"


def test_ended_and_unknown_calls(sim):
    call_id = ok(sim.start("R039", "D01"))["call_id"]
    sim.step(call_id)
    assert ok(sim.end(call_id))["status"] == "ENDED"
    assert ok(sim.end(call_id))["status"] == "ENDED"
    fails(sim.text(call_id, line("D01", 2)), 409, "CALL_ENDED")
    fails(sim.voice(call_id), 409, "CALL_ENDED")
    for response in (sim.client.get("/api/calls/nope/state"), sim.end("nope"), sim.text("nope", "hello"),
                     sim.voice("nope")):
        fails(response, 404, "CALL_NOT_FOUND")


def test_simulated_text_must_follow_the_script(sim):
    call_id = ok(sim.start("R039", "D01"))["call_id"]
    failure = fails(sim.text(call_id, "Something else entirely"), 409, "SCRIPT_MISMATCH")
    assert failure["details"]["expected"] == line("D01", 1)
    assert sim.state(call_id)["conversation"]["turns"] == 0
    assert ok(sim.text(call_id, "  " + line("D01", 1).upper() + " "))["status"] == "OK"


def test_voice_output_can_be_switched_off(sim):
    start = ok(sim.start("R039", "D01", voice_output=False))
    assert start["audio"] is None
    assert {p["role"]: p["label"] for p in start["state"]["providers"]}["tts"] == "OFF"
    body = sim.step(start["call_id"], "v")
    assert body["audio"] is None and any("switched off" in n for n in body["notices"])


# --------------------------------------------------------------------------- metrics and CORS

def test_latency_metrics(sim):
    call_id = ok(sim.start("R039", "D01"))["call_id"]
    sim.play(call_id, "vvtvv")
    metrics = ok(sim.client.get("/api/metrics/latency"))
    simulated = metrics["SIMULATED"]
    assert simulated["turns"] == 5 and metrics["LIVE"]["turns"] == 0
    assert simulated["stages"]["stt_ms"]["n"] == 4 and simulated["stages"]["total_ms"]["n"] == 5
    assert simulated["stages"]["total_ms"]["p50"] is not None
    assert simulated["stages"]["total_ms"]["p95"] is None          # fewer than 20 measurements
    assert "not provider latencies" in metrics["note"]


def test_percentile_is_nearest_rank():
    assert percentile([], 0.5) is None
    assert percentile([7], 0.95) == 7
    values = list(range(1, 21))
    assert percentile(values, 0.5) == 10 and percentile(values, 0.95) == 19 and percentile(values, 1.0) == 20


def test_cors_allows_only_the_local_console(sim):
    preflight = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"}
    allowed = sim.client.options("/api/calls/start", headers={"Origin": "http://localhost:5173", **preflight})
    assert allowed.status_code == 200
    assert allowed.headers["access-control-allow-origin"] == "http://localhost:5173"
    refused = sim.client.options("/api/calls/start", headers={"Origin": "http://evil.example", **preflight})
    assert "access-control-allow-origin" not in refused.headers


def test_live_speech_clients_are_closed_when_the_call_ends(live):
    rig = live("CS04")
    call_id = ok(rig.start("R039", mode="LIVE"))["call_id"]
    handle = rig.handle(call_id)
    clients = [handle.stt._client._http, handle.tts._client._http]
    assert not any(c.is_closed for c in clients)
    ok(rig.end(call_id))
    assert all(c.is_closed for c in clients)


def test_voice_limits_are_explained_for_a_retailer_whose_language_has_no_verified_voice(live):
    rig = live("CS04", "CS04")
    tamil = ok(rig.start("R010", mode="LIVE"))
    assert tamil["state"]["retailer"]["preferred_language"] == "Tamil"
    assert any("Tamil is this retailer's preferred language" in n and "callback" in n for n in tamil["notices"])
    assert "Tamil" in tamil["opening_line"]               # the Phase 4 opening still offers the language (as text)
    hindi = ok(rig.start("R039", mode="LIVE"))
    assert hindi["notices"] == []
