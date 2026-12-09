"""Every scenario through the API gives the same result as the Phase 4 scenario runner.

All 31 scenarios (the 19 workbook Call_Scenarios, the Phase 4 test cases, the two Phase 5
demos and the Phase 6 callback demo) are played through ``POST /turn/text``. The featured demos are played
again with voice turns (scripted speech-to-text) alternating with text turns, and again
fully by voice. The API must reproduce the runner's replies, final state, outcome and
order exactly: the API adds a channel, not behaviour.
"""

from __future__ import annotations

import dataclasses
import re

import pytest
from fastapi.testclient import TestClient
from voice_helpers import tone

from app.agent.scenarios import SIMULATED, evaluate, run_scenario
from app.agent.scripted_provider import say
from app.api.app import create_app
from app.api.calls import CallManager
from app.api.demos import (
    ALL_SCENARIOS,
    ALL_SCENARIOS_BY_ID,
    DEMOS,
    DEMOS_BY_SCENARIO,
    PHASE5_SCENARIOS,
    PHASE6_SCENARIOS,
)
from app.data.repository import connect, list_call_scenarios

PLAYS = [(s.scenario_id, "text") for s in ALL_SCENARIOS] + \
        [(d.scenario_id, pattern) for d in DEMOS for pattern in ("mixed", "voice")]


@pytest.fixture(scope="module")
def client(settings, loaded_db):
    with TestClient(create_app(CallManager(settings))) as test_client:
        yield test_client


_EXPECTED: dict[str, dict] = {}


def expected(scenario_id: str, database, settings) -> dict:
    """The scenario runner's result (computed once per scenario, on a disposable database)."""
    if scenario_id in _EXPECTED:
        return _EXPECTED[scenario_id]
    conn = connect(database)
    try:
        run = run_scenario(ALL_SCENARIOS_BY_ID[scenario_id], conn, settings, mode=SIMULATED)
        result = evaluate(run)
    finally:
        conn.close()
    orders = [r.order for r in run.results if r.order is not None]
    _EXPECTED[scenario_id] = {"passed": result.passed, "failed": [c.description for c in result.checks if c.passed is False],
            "outcome": result.outcome, "final_state": result.final_state, "blocked": run.start.blocked,
            "opening": run.start.opening_line, "replies": [same(r.reply) for r in run.results],
            "languages": [r.language for r in run.results],
            "order": orders[-1] if orders else None}
    return _EXPECTED[scenario_id]


def same(text: str) -> str:
    """Order IDs are random per run; everything else in a reply must match exactly."""
    return re.sub(r"ORD-[0-9A-F]{12}", "ORD-…", text)


def channel(pattern: str, index: int) -> str:
    return {"text": "t", "voice": "v", "mixed": "vt"[index % 2]}[pattern]


def play(client: TestClient, scenario_id: str, pattern: str) -> tuple[dict, list[dict], dict]:
    scenario = ALL_SCENARIOS_BY_ID[scenario_id]
    start = client.post("/api/calls/start", json={"retailer_id": scenario.retailer_id, "scenario_id": scenario_id})
    assert start.status_code == 200, start.text
    call_id = start.json()["call_id"]
    bodies = []
    while (state := client.get(f"/api/calls/{call_id}/state").json())["script"]["next_line"] is not None:
        if channel(pattern, len(bodies)) == "v":
            response = client.post(f"/api/calls/{call_id}/turn/audio",
                                   files={"audio": ("turn.wav", tone(0.8), "audio/wav")})
        else:
            response = client.post(f"/api/calls/{call_id}/turn/text", json={"text": state["script"]["next_line"]})
        assert response.status_code == 200, response.text
        bodies.append(response.json())
    assert client.post(f"/api/calls/{call_id}/end").status_code == 200
    return start.json(), bodies, client.get(f"/api/calls/{call_id}/state").json()


@pytest.mark.parametrize(("scenario_id", "pattern"), PLAYS, ids=[f"{s}-{p}" for s, p in PLAYS])
def test_api_reproduces_the_scenario_runner(client, scratch_db, scratch_settings, scenario_id, pattern):
    want = expected(scenario_id, scratch_db, scratch_settings)
    assert want["passed"], want["failed"]
    start, bodies, state = play(client, scenario_id, pattern)

    assert start["blocked"] is want["blocked"]
    assert start["opening_line"] == want["opening"]
    assert [same(b["agent_text"]) for b in bodies] == want["replies"]
    assert [b["agent_language"] for b in bodies] == want["languages"]
    assert all(b["status"] == "OK" for b in bodies)
    assert [b["channel"] for b in bodies] == ["voice" if channel(pattern, i) == "v" else "text"
                                              for i in range(len(bodies))]
    assert state["status"] == ("BLOCKED" if want["blocked"] else "ENDED")
    assert state["conversation"]["outcome"] == want["outcome"]
    if not want["blocked"]:
        assert state["conversation"]["state"] == want["final_state"]
    if want["order"] is None:
        assert state["current_order"] is None
    else:
        lines = [(x["sku_id"], x["quantity_units"]) for x in state["current_order"]["lines"]]
        assert lines == [(x["sku_id"], x["quantity_units"]) for x in want["order"]["lines"]]
        assert state["current_order"]["status"] == want["order"]["status"]


def test_every_workbook_call_scenario_is_playable(conn):
    workbook = {s.scenario_id for s in list_call_scenarios(conn)}
    assert len(workbook) == 19
    assert workbook <= set(ALL_SCENARIOS_BY_ID)


def test_the_featured_demos():
    assert [d.number for d in DEMOS] == list(range(1, 14))
    assert {s.scenario_id for s in PHASE5_SCENARIOS} == {"D01", "D02"}
    assert {s.scenario_id for s in PHASE6_SCENARIOS} == {"D03"}
    assert {"T06", "T11", "D03"} <= set(DEMOS_BY_SCENARIO)          # recommendation, cross-sell, callback
    assert DEMOS_BY_SCENARIO["T05"].number == 10 and ALL_SCENARIOS_BY_ID["T05"].retailer_id == "R001"
    for demo in DEMOS:
        assert demo.scenario.scenario_id == demo.scenario_id and demo.highlights


@pytest.mark.parametrize("scenario_id, real, invented", [("D01", "14 पीस", "15 पीस"), ("D02", "14 pieces", "15 pieces")])
def test_the_personalised_line_is_checked_against_the_real_history(scratch_db, scratch_settings, scenario_id,
                                                                   real, invented):
    scenario = ALL_SCENARIOS_BY_ID[scenario_id]
    personalised = scenario.turns[1]
    *tools, line = personalised.model
    assert real in line.content[0]["text"]
    broken = dataclasses.replace(personalised, model=(*tools, say(line.content[0]["text"].replace(real, invented))))
    mutated = dataclasses.replace(scenario, turns=(scenario.turns[0], broken, *scenario.turns[2:]))
    database = connect(scratch_db)
    try:
        result = evaluate(run_scenario(mutated, database, scratch_settings))
    finally:
        database.close()
    assert [c.description for c in result.checks if c.passed is False] == [
        c.description for c in result.checks if "personalised line" in c.description]
