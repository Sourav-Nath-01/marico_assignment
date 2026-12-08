"""All conversation scenarios, SIMULATED (scripted model responses; no LLM is called).

Every workbook Call_Scenario (CS01-CS19) and every Phase 4 agent test case runs
end to end through the orchestrator, tool registry, order engine and call
records, and is judged on structured outcomes and invariants. The mutation tests
at the end break one safeguard at a time and show the checks catch it, so a
green run cannot come from checks that assert nothing.
"""

from __future__ import annotations

import dataclasses
import shutil

import pytest

from app.agent.conversation_state import ConversationState
from app.agent.guards import ConfirmationReading, Decision
from app.agent.orchestrator import CallAgent
from app.agent.scenarios import (
    SCENARIOS,
    SCENARIOS_BY_ID,
    SIMULATED,
    TEST_CASES,
    ScenarioResult,
    evaluate,
    run_all,
    run_scenario,
)
from app.agent.settings import AgentSettings
from app.agent.tool_registry import ToolRegistry
from app.agent.tools import TOOLS_BY_NAME
from app.data.repository import connect, list_call_scenarios


def play(scenario_id: str, scratch_db, settings, **kwargs) -> ScenarioResult:
    connection = connect(scratch_db)
    try:
        return evaluate(run_scenario(SCENARIOS_BY_ID[scenario_id], connection, settings, **kwargs))
    finally:
        connection.close()


def failures(result: ScenarioResult) -> list[str]:
    return [c.description + (f" ({c.error})" if c.error else "") for c in result.checks if c.passed is False]


@pytest.mark.parametrize("scenario_id", [s.scenario_id for s in SCENARIOS])
def test_scenario(scenario_id, scratch_db, scratch_settings):
    result = play(scenario_id, scratch_db, scratch_settings)
    assert result.mode == "SIMULATED" and not result.error
    assert not failures(result), failures(result)
    assert all(c.passed is True for c in result.checks)          # nothing is skipped in a SIMULATED run


@pytest.mark.parametrize("case", list(TEST_CASES), ids=lambda case: case.replace(" ", "_"))
def test_phase4_agent_case(case, loaded_db, tmp_path, scratch_settings):
    """The 19 agent test cases of the Phase 4 brief, each through the scenario(s) that exercise it."""
    for scenario_id in TEST_CASES[case].split(", "):
        path = tmp_path / f"{scenario_id}.db"
        shutil.copyfile(loaded_db, path)
        result = play(scenario_id, path, scratch_settings)
        assert result.passed, (scenario_id, failures(result))


@pytest.mark.parametrize("scenario_id", ["CS01", "CS05", "CS17", "T19"])
def test_scenarios_also_pass_with_state_notes_in_the_user_turn(scenario_id, scratch_db, scratch_settings):
    result = play(scenario_id, scratch_db, scratch_settings, agent_settings=AgentSettings(state_note_mode="user_text"))
    assert not failures(result), failures(result)


def test_every_call_scenario_and_every_test_case_is_covered(conn):
    workbook = {s.scenario_id: s for s in list_call_scenarios(conn)}
    assert set(workbook) == {f"CS{i:02d}" for i in range(1, 20)}
    for scenario_id, row in workbook.items():
        assert SCENARIOS_BY_ID[scenario_id].title.startswith(row.scenario_name)
    assert len(TEST_CASES) == 19
    for covered_by in TEST_CASES.values():
        assert all(item in SCENARIOS_BY_ID for item in covered_by.split(", "))


def test_scenario_outcomes_cover_every_kind_of_ending(scratch_db, scratch_settings):
    results = run_all(SCENARIOS, mode=SIMULATED, settings=scratch_settings, database=scratch_db)
    assert all(r.passed for r in results)
    assert {r.outcome for r in results} == {"ORDER_CONFIRMED", "CALLBACK_REQUESTED", "ESCALATED", "NO_ORDER",
                                            "WRONG_PARTY", "DO_NOT_CALL_REQUESTED", "PERMISSION_DECLINED",
                                            "BLOCKED_DO_NOT_CALL"}


# ---------------------------------------------------------------------- mutation tests: the checks have teeth


def test_checks_catch_a_disabled_output_guard(monkeypatch, scratch_db, scratch_settings):
    monkeypatch.setattr(CallAgent, "_output_problems", lambda self, session, reply: [])
    failed = failures(play("T19", scratch_db, scratch_settings))
    assert "no reply says an order is confirmed before the order engine confirmed one" in failed
    assert "no reply promises a discount, scheme or delivery date" in failed


def test_checks_catch_a_leaked_confirmation_token(monkeypatch, scratch_db, scratch_settings):
    original = ToolRegistry._tool_prepare_order_readback

    def leaky(self, session, args):
        data = original(self, session, args)
        if session.pending_confirmation is not None:
            data["debug"] = session.pending_confirmation.token.get_secret_value()
        return data

    monkeypatch.setattr(ToolRegistry, "_tool_prepare_order_readback", leaky)
    assert "no confirmation token appeared in any model request" in failures(play("CS01", scratch_db, scratch_settings))


def test_checks_catch_a_confirmation_that_ignores_the_backend_rule(monkeypatch, scratch_db, scratch_settings):
    monkeypatch.setattr("app.agent.tool_registry.read_confirmation",
                        lambda text: ConfirmationReading(Decision.CONFIRM, "explicit", "forced"))
    failed = failures(play("T18", scratch_db, scratch_settings))
    assert "nothing was confirmed on the ambiguous turns" in failed


def test_checks_catch_a_tool_allowed_before_identity(monkeypatch, scratch_db, scratch_settings):
    spec = TOOLS_BY_NAME["get_retailer_context"]
    monkeypatch.setitem(TOOLS_BY_NAME, "get_retailer_context", dataclasses.replace(
        spec, allowed_states=spec.allowed_states | {ConversationState.IDENTITY_PENDING}))
    failed = failures(play("T02", scratch_db, scratch_settings))
    assert any("refused get_retailer_context on turn 1" in f for f in failed)


def test_checks_catch_an_order_that_exceeds_stock(monkeypatch, scratch_db, scratch_settings):
    from app.agent import scenarios

    scenario = scenarios.SCENARIOS_BY_ID["CS13"]
    edited = dataclasses.replace(scenario, checks=(scenarios.confirmed_exactly({"P008": 30}),))
    monkeypatch.setitem(scenarios.SCENARIOS_BY_ID, "CS13", edited)
    failed = failures(play("CS13", scratch_db, scratch_settings))
    assert failed == ["exactly one confirmed order, containing exactly P008 x 30"]
