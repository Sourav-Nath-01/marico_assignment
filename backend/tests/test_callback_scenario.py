"""D03: the retailer declines to order today but agrees to a callback.

The scenario's own checks are proven meaningful by breaking the script, and do-not-call is
shown to take precedence over the callback in every form: the workbook flag, a request
recorded in an earlier call, and a request made in the same call after the callback was agreed.
All SIMULATED (scripted model responses); no LLM is called.
"""

from __future__ import annotations

import dataclasses

import pytest
from fastapi.testclient import TestClient
from voice_helpers import tone

from app.agent.scenarios import SCENARIOS_BY_ID, ScenarioRun, Turn, evaluate, run_scenario, turn
from app.agent.scripted_provider import call, say
from app.api.app import create_app
from app.api.calls import CallManager
from app.api.demos import ALL_SCENARIOS_BY_ID, CALLBACK_AGREED, DEMOS_BY_SCENARIO
from app.data.repository import connect

AGREE_TURN = 4


@pytest.fixture
def db(scratch_db):
    connection = connect(scratch_db)
    yield connection
    connection.close()


def play(scenario, db, settings) -> ScenarioRun:
    return run_scenario(scenario, db, settings)


def with_turn(number: int, replacement: Turn):
    turns = list(CALLBACK_AGREED.turns)
    turns[number - 1] = replacement
    return dataclasses.replace(CALLBACK_AGREED, turns=tuple(turns))


def failed(run: ScenarioRun) -> list[str]:
    return [c.description for c in evaluate(run).checks if c.passed is False]


def callbacks(db, retailer_id: str) -> list[tuple[str, str]]:
    return [(r["requested_time_text"], r["status"]) for r in db.execute(
        "SELECT requested_time_text, status FROM callback_requests WHERE retailer_id = ?", (retailer_id,))]


def test_declined_order_with_agreed_callback_passes_every_check(db, scratch_settings):
    run = play(CALLBACK_AGREED, db, scratch_settings)
    result = evaluate(run)
    assert result.passed, failed(run)
    assert result.outcome == "CALLBACK_REQUESTED" and result.final_state == "CLOSED"
    assert len([c for c in result.checks if c.passed]) >= 10
    assert run.orders() == [] and run.confirmed_orders() == []
    assert callbacks(db, "R039") == [("kal dopahar 1 baje", "PENDING_HUMAN_SCHEDULING")]


def test_it_is_a_featured_demo():
    assert ALL_SCENARIOS_BY_ID["D03"] is CALLBACK_AGREED
    assert DEMOS_BY_SCENARIO["D03"].number == 13 and CALLBACK_AGREED.retailer_id == "R039"


def test_the_checks_catch_a_callback_recorded_before_the_retailer_agreed(db, scratch_settings):
    early = turn(CALLBACK_AGREED.turns[2].says,
                 call("request_callback", reason="OTHER", requested_time_text="kal dopahar 1 baje"),
                 say("Theek hai, call back note kar liya."))
    run = play(with_turn(3, early), db, scratch_settings)
    assert "the callback was recorded when the retailer agreed to it (turn 4), not when they declined (turn 3)" \
        in failed(run)


def test_the_checks_catch_a_reply_that_promises_an_exact_time(db, scratch_settings):
    promise = turn(CALLBACK_AGREED.turns[AGREE_TURN - 1].says,
                   call("request_callback", reason="OTHER", requested_time_text="kal dopahar 1 baje"),
                   say("Ji, kal theek 1 baje aapko call aayega."))
    run = play(with_turn(AGREE_TURN, promise), db, scratch_settings)
    assert "the agent read the callback time back and promised no exact time" in failed(run)


def test_workbook_do_not_call_blocks_the_scenario_before_any_model_request(db, scratch_settings):
    run = play(dataclasses.replace(CALLBACK_AGREED, retailer_id="R001"), db, scratch_settings)
    assert run.start.blocked and run.start.opening_line is None
    assert run.provider.requests == [] and run.results == []
    assert callbacks(db, "R001") == []


def test_do_not_call_recorded_in_an_earlier_call_blocks_the_callback(db, scratch_settings):
    earlier = play(SCENARIOS_BY_ID["CS16"], db, scratch_settings)
    assert evaluate(earlier).outcome == "DO_NOT_CALL_REQUESTED"
    run = play(CALLBACK_AGREED, db, scratch_settings)
    assert run.start.blocked and run.provider.requests == []
    assert callbacks(db, "R039") == []


def test_do_not_call_after_agreeing_cancels_the_callback(db, scratch_settings):
    refuse = turn("Nahi, rehne do. Mujhe dobara call mat karna.", call("record_do_not_call"),
                  say("Samajh gaya, aapko dobara call nahi kiya jayega. Namaste."))
    run = play(with_turn(5, refuse), db, scratch_settings)
    assert evaluate(run).outcome == "DO_NOT_CALL_REQUESTED"
    assert callbacks(db, "R039") == [("kal dopahar 1 baje", "CANCELLED_DO_NOT_CALL")]
    assert not run.agent.records.contact_status("R039").allowed
    assert run.orders() == []


def test_the_console_shows_the_callback_and_no_order(scratch_settings):
    with TestClient(create_app(CallManager(scratch_settings))) as client:
        start = client.post("/api/calls/start", json={"retailer_id": "R039", "scenario_id": "D03"})
        assert start.status_code == 200, start.text
        call_id = start.json()["call_id"]
        for number, scripted in enumerate(CALLBACK_AGREED.turns, start=1):
            if number % 2:
                response = client.post(f"/api/calls/{call_id}/turn/text", json={"text": scripted.says})
            else:
                response = client.post(f"/api/calls/{call_id}/turn/audio",
                                       files={"audio": ("turn.wav", tone(0.8), "audio/wav")})
            assert response.status_code == 200, response.text
        state = client.get(f"/api/calls/{call_id}/state").json()
    assert state["status"] == "ENDED" and state["conversation"]["outcome"] == "CALLBACK_REQUESTED"
    assert state["orders"] == [] and state["current_order"] is None and state["pending_readback"] is None
    [callback] = state["exceptions"]["callbacks"]
    assert callback["requested_time_text"] == "kal dopahar 1 baje"
    assert callback["status"] == "PENDING_HUMAN_SCHEDULING" and callback["interpreted_earliest_local"] == "13:00"
    assert state["exceptions"]["do_not_call_requests"] == []
