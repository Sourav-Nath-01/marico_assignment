"""Orchestrator safety: fail-closed startup, provider failures, limits, history integrity, guards, logging."""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3

import pytest

from app.agent import responses
from app.agent.conversation_state import ConversationState
from app.agent.orchestrator import AgentStartupError, CallAgent
from app.agent.provider import ProviderError, ProviderErrorCode
from app.agent.scenarios import SCENARIOS_BY_ID, run_scenario
from app.agent.scripted_provider import ScriptedProvider, ScriptedResponse, call, calls, refuse, say, say_readback
from app.agent.settings import AgentSettings
from app.data.repository import connect
from app.domain.orders import OrderStatus

S = ConversationState
OPENING = [call("verify_retailer", outcome="CONFIRMED_RETAILER"), say("Kya do minute baat kar sakte hain?"),
           call("record_conversation_permission", decision="GRANTED"), say("Boliye, kya chahiye?")]
ADD_P001 = [call("add_order_item", sku_id="P001", quantity_units=10), say("10 piece jod diye. Aur kuch?")]


@pytest.fixture
def db(scratch_db):
    connection = connect(scratch_db)
    yield connection
    connection.close()


def make(db, settings, script, **agent_settings) -> tuple[CallAgent, ScriptedProvider]:
    provider = ScriptedProvider(script)
    return CallAgent(db, settings, provider, agent_settings=AgentSettings(**agent_settings)), provider


def open_call(agent: CallAgent, retailer_id: str = "R039") -> None:
    agent.start_call(retailer_id)
    agent.handle_turn("Haan ji, Anand Stores bol raha hoon")
    agent.handle_turn("Haan boliye")
    assert agent.session.state is S.ACTIVE


def escalation_reasons(agent: CallAgent) -> list[str]:
    return [row["reason"] for row in agent.records.record_details(agent.session.call_id)["escalations"]]


# ---------------------------------------------------------------------- fail closed


def test_the_agent_refuses_to_start_if_any_trigger_is_missing(loaded_db, tmp_path, scratch_settings):
    source = connect(loaded_db)
    try:
        triggers = [r[0] for r in source.execute("SELECT name FROM sqlite_schema WHERE type = 'trigger'")]
    finally:
        source.close()
    assert len(triggers) >= 20
    for name in triggers:
        path = tmp_path / f"{name}.db"
        shutil.copyfile(loaded_db, path)
        connection = connect(path)
        try:
            connection.execute(f'DROP TRIGGER "{name}"')
            with pytest.raises(AgentStartupError, match="integrity trigger"):
                CallAgent(connection, scratch_settings, ScriptedProvider([]))
        finally:
            connection.close()


def test_the_agent_refuses_to_start_without_foreign_keys_or_on_an_older_schema(scratch_db, scratch_settings):
    raw = sqlite3.connect(scratch_db)
    try:
        with pytest.raises(AgentStartupError, match="foreign keys"):
            CallAgent(raw, scratch_settings, ScriptedProvider([]))
    finally:
        raw.close()
    connection = connect(scratch_db)
    try:
        connection.execute("PRAGMA user_version = 4")
        with pytest.raises(AgentStartupError, match="not exactly schema v5"):
            CallAgent(connection, scratch_settings, ScriptedProvider([]))
    finally:
        connection.close()


@pytest.mark.parametrize("retailer_id", ["R001", "R025", "R082"])
def test_a_do_not_call_retailer_is_blocked_before_any_model_request(db, scratch_settings, retailer_id):
    agent, provider = make(db, scratch_settings, [say("should never be used")])
    start = agent.start_call(retailer_id)
    assert start.blocked and start.opening_line is None and provider.requests == []
    with pytest.raises(RuntimeError, match="no call in progress"):
        agent.handle_turn("Hello?")


def test_a_retailer_who_asked_not_to_be_called_is_blocked_next_time(db, scratch_settings):
    agent, _ = make(db, scratch_settings, [*OPENING, call("record_do_not_call"), say("Maafi, namaste.")])
    open_call(agent)
    assert agent.handle_turn("Mujhe dobara call mat karna").outcome == "DO_NOT_CALL_REQUESTED"
    again, provider = make(db, scratch_settings, [say("never")])
    assert again.start_call("R039").blocked and provider.requests == []


# ---------------------------------------------------------------------- provider failures


def test_a_provider_failure_keeps_the_state_and_the_order(db, scratch_settings):
    script = [*OPENING, *ADD_P001, ProviderError(ProviderErrorCode.TIMEOUT, "slow"),
              call("prepare_order_readback"), say_readback(), call("record_confirmation_decision", decision="CONFIRM"),
              say("Confirm ho gaya.")]
    agent, _ = make(db, scratch_settings, script)
    open_call(agent)
    agent.handle_turn("Parachute 500 ml ke 10")
    failed = agent.handle_turn("Bas itna hi, read back kar do")
    assert failed.provider_error == "TIMEOUT" and failed.reply == responses.text("repeat_please", "Hinglish")
    assert failed.state is S.ORDER_IN_PROGRESS and failed.order["lines"][0]["quantity_units"] == 10
    agent.handle_turn("Read back kar do")
    assert agent.handle_turn("Haan, confirm kijiye").order["status"] == "CONFIRMED"


def test_repeated_failures_end_the_call_with_a_follow_up_for_a_person(db, scratch_settings):
    script = [*OPENING, *ADD_P001, ProviderError(ProviderErrorCode.RATE_LIMITED, "429"),
              ProviderError(ProviderErrorCode.OVERLOADED, "529")]
    agent, _ = make(db, scratch_settings, script)
    open_call(agent)
    agent.handle_turn("Parachute 500 ml ke 10")
    order_id = agent.session.active_order_id
    agent.handle_turn("Aur?")
    last = agent.handle_turn("Hello?")
    assert last.ended and last.state is S.CLOSED and last.outcome == "ENDED_WITHOUT_CLOSING"
    assert last.reply == responses.text("service_failure_end", agent.session.current_language)
    assert escalation_reasons(agent) == ["AGENT_SERVICE_FAILURE"]
    assert agent.orders.get_order(order_id).order_status is OrderStatus.CANCELLED     # unconfirmed draft only


def test_a_failure_after_a_confirmed_order_says_the_order_stands(db, scratch_settings):
    script = [*OPENING, call("add_order_item", sku_id="P001", quantity_units=10), call("prepare_order_readback"),
              say_readback(), call("record_confirmation_decision", decision="CONFIRM"), say("Confirm ho gaya."),
              ProviderError(ProviderErrorCode.SERVER_ERROR, "500"), ProviderError(ProviderErrorCode.SERVER_ERROR, "500")]
    agent, _ = make(db, scratch_settings, script)
    open_call(agent)
    agent.handle_turn("Parachute 500 ml ke 10")
    agent.handle_turn("Haan, confirm kijiye")
    agent.handle_turn("Aur kuch?")
    last = agent.handle_turn("Hello?")
    assert last.reply == responses.text("service_failure_end_after_order", agent.session.current_language)
    assert last.order["status"] == "CONFIRMED" and last.outcome == "ORDER_CONFIRMED"


def test_a_failure_before_identity_ends_without_an_escalation(db, scratch_settings):
    agent, _ = make(db, scratch_settings, [ProviderError(ProviderErrorCode.CONNECTION, "x"),
                                           ProviderError(ProviderErrorCode.CONNECTION, "x")])
    agent.start_call("R039")
    agent.handle_turn("Haan ji")
    last = agent.handle_turn("Hello?")
    assert last.ended and last.reply == responses.text("service_failure_end_unverified", "Hindi")
    assert escalation_reasons(agent) == []


@pytest.mark.parametrize("step, code", [
    (refuse("cyber"), "MODEL_REFUSAL"),
    (ScriptedResponse([{"type": "tool_use", "name": "end_call", "input": {}}], stop_reason="tool_use"),
     "MALFORMED_RESPONSE"),
    (ScriptedResponse([{"type": "text", "text": "   "}]), "MALFORMED_RESPONSE"),
])
def test_refusals_and_malformed_responses_are_contained(db, scratch_settings, step, code):
    agent, _ = make(db, scratch_settings, [*OPENING, step])
    open_call(agent)
    result = agent.handle_turn("Parachute 500 ml ke 10")
    assert result.provider_error == code and result.state is S.ACTIVE and not result.ended


# ---------------------------------------------------------------------- limits and history integrity


def test_the_tool_round_limit_stops_a_looping_model(db, scratch_settings):
    loop = [call("get_order_summary") for _ in range(10)]
    agent, provider = make(db, scratch_settings, [*OPENING, *loop], max_tool_rounds=3)
    open_call(agent)
    result = agent.handle_turn("Kya order bana?")
    assert "MAX_TOOL_ROUNDS" in result.guard_events and len(result.tool_calls) == 3
    assert result.reply == responses.text("repeat_please", "Hinglish") and provider.remaining == 7


def test_only_the_allowed_number_of_tools_runs_per_response(db, scratch_settings):
    many = calls(("check_inventory", {"sku_id": "P001", "requested_units": 1}),
                 ("check_inventory", {"sku_id": "P002", "requested_units": 1}),
                 ("add_order_item", {"sku_id": "P001", "quantity_units": 1}),
                 ("add_order_item", {"sku_id": "P002", "quantity_units": 1}))
    agent, provider = make(db, scratch_settings, [*OPENING, many, say("Theek hai.")], max_tools_per_response=2)
    open_call(agent)
    result = agent.handle_turn("Sab bhej do")
    assert [a.code for a in result.tool_calls] == ["OK", "OK", "TOO_MANY_TOOL_CALLS", "TOO_MANY_TOOL_CALLS"]
    assert result.order is None
    sent = provider.requests[-1]["messages"]
    uses = [b["id"] for b in sent[-2]["content"] if b["type"] == "tool_use"]
    assert [b["tool_use_id"] for b in sent[-1]["content"]] == uses


def test_a_truncated_tool_call_is_never_executed(db, scratch_settings):
    cut = ScriptedResponse([{"type": "tool_use", "id": "toolu_cut", "name": "add_order_item",
                             "input": {"sku_id": "P001", "quantity_units": 10}}], stop_reason="max_tokens")
    agent, _ = make(db, scratch_settings, [*OPENING, cut, say("Dobara bataiye?")])
    open_call(agent)
    result = agent.handle_turn("Parachute 500 ml ke 10")
    assert [a.code for a in result.tool_calls] == ["TRUNCATED_TOOL_CALL"] and result.order is None


def test_a_truncated_reply_is_never_spoken(db, scratch_settings):
    cut = ScriptedResponse([{"type": "text", "text": "Aapka order 10 Parachute ka hai aur"}], stop_reason="max_tokens")
    agent, _ = make(db, scratch_settings, [*OPENING, cut, say("Kitne piece chahiye?")])
    open_call(agent)
    result = agent.handle_turn("Parachute chahiye")
    assert result.reply == "Kitne piece chahiye?" and "REPLY_TRUNCATED" in result.guard_events


def test_a_repeated_confirmation_in_one_turn_reaches_the_engine_once(db, scratch_settings):
    script = [*OPENING, call("add_order_item", sku_id="P001", quantity_units=10), call("prepare_order_readback"),
              say_readback(),
              calls(("record_confirmation_decision", {"decision": "CONFIRM"}),
                    ("record_confirmation_decision", {"decision": "CONFIRM"})), say("Confirm ho gaya.")]
    agent, _ = make(db, scratch_settings, script)
    open_call(agent)
    agent.handle_turn("Parachute 500 ml ke 10")
    result = agent.handle_turn("Haan, confirm kijiye")
    # the second call is stopped by the state gate (the order is no longer awaiting confirmation)
    assert [(a.code, a.ok) for a in result.tool_calls] == [("CONFIRMED", True), ("TOOL_NOT_ALLOWED_IN_STATE", False)]
    assert agent.session.confirmed_order_ids == agent.session.order_ids
    assert db.execute("SELECT COUNT(*) FROM confirmation_idempotency").fetchone()[0] == 1


def _check_history(requests: list[dict]) -> None:
    for request in requests:
        messages = request["messages"]
        roles = [m["role"] for m in messages if m["role"] != "system"]
        assert all(a != b for a, b in zip(roles, roles[1:])), roles           # user and assistant alternate
        for i, message in enumerate(messages):
            if message["role"] == "system":
                assert i > 0 and messages[i - 1]["role"] == "user"
                assert i == len(messages) - 1 or messages[i + 1]["role"] == "assistant"
            if message["role"] == "assistant" and isinstance(message["content"], list):
                uses = [b["id"] for b in message["content"] if b["type"] == "tool_use"]
                if uses:
                    results = [b["tool_use_id"] for b in messages[i + 1]["content"] if b["type"] == "tool_result"]
                    assert results == uses


@pytest.mark.parametrize("scenario_id", ["CS01", "CS05", "CS08", "CS17", "T18", "T19"])
@pytest.mark.parametrize("mode", ["system_message", "user_text"])
def test_history_obeys_the_api_rules(db, scratch_settings, scenario_id, mode):
    run = run_scenario(SCENARIOS_BY_ID[scenario_id], db, scratch_settings,
                       agent_settings=AgentSettings(state_note_mode=mode))
    _check_history(run.provider.requests)
    has_system = any(m["role"] == "system" for r in run.provider.requests for m in r["messages"])
    assert has_system is (mode == "system_message")


# ---------------------------------------------------------------------- what the model sees, what is logged


def test_no_order_or_history_reaches_the_model_before_both_gates(db, scratch_settings):
    run = run_scenario(SCENARIOS_BY_ID["CS01"], db, scratch_settings)
    first_two_turns = json.dumps(run.provider.requests[:3], ensure_ascii=False)
    assert "purchase_history" not in first_two_turns and "order:" not in first_two_turns
    assert "purchase_history" in json.dumps(run.provider.requests[3:], ensure_ascii=False)


def test_the_model_is_told_about_switches_and_unclear_audio(db, scratch_settings):
    switch = json.dumps(run_scenario(SCENARIOS_BY_ID["CS05"], db, scratch_settings).provider.requests,
                        ensure_ascii=False)
    assert "switched from Hindi to English" in switch
    unclear = json.dumps(run_scenario(SCENARIOS_BY_ID["CS18"], db, scratch_settings).provider.requests,
                         ensure_ascii=False)
    assert "transcript_confidence: LOW" in unclear


def test_logs_hold_no_secret_token_or_conversation_text(db, scratch_settings, monkeypatch, caplog):
    secret = "sk-ant-test-NOT-A-REAL-KEY-9876543210"
    monkeypatch.setenv("ANTHROPIC_API_KEY", secret)
    caplog.set_level(logging.DEBUG)
    run = run_scenario(SCENARIOS_BY_ID["CS01"], db, scratch_settings)
    assert run.tokens and all(token not in caplog.text for token in run.tokens)
    assert secret not in caplog.text
    assert "stock kam hai" not in caplog.text and "Anand Stores bol raha" not in caplog.text
    assert "tool call_id=" in caplog.text and "name=record_confirmation_decision code=CONFIRMED" in caplog.text


# ---------------------------------------------------------------------- reply guards


def test_the_backend_speaks_the_canonical_readback_after_a_lead_in(db, scratch_settings):
    script = [*OPENING, call("add_order_item", sku_id="P001", quantity_units=10), call("prepare_order_readback"),
              say("Theek hai, order taiyaar hai."),
              call("record_confirmation_decision", decision="CONFIRM"), say("Confirm ho gaya.")]
    agent, _ = make(db, scratch_settings, script)
    open_call(agent)
    result = agent.handle_turn("Parachute 500 ml ke 10")
    canonical = agent.session.pending_confirmation.readback_text
    assert "READBACK_SPOKEN_BY_BACKEND" in result.guard_events
    assert result.reply == f"Theek hai, order taiyaar hai.\n{canonical}"
    assert "(P001): 10 " in canonical and "= ₹1760" in canonical or "= INR 1760" in canonical
    assert agent.handle_turn("Haan, confirm kijiye").order["status"] == "CONFIRMED"


def test_figures_restated_by_the_model_are_never_spoken(db, scratch_settings):
    # the model "translates" the order itself: first with a wrong total (withheld by the amount guard),
    # then with the right figures in its own words - still not spoken: only the canonical text is
    script = [*OPENING, call("add_order_item", sku_id="P001", quantity_units=10), call("prepare_order_readback"),
              say("Aapka order: Parachute 500 ml ke 10 piece, Rs 176 ke hisaab se kul Rs 1706. Confirm karein?"),
              say("Aapka order: Parachute 500 ml ke 10 piece, Rs 176 each, kul Rs 1760. Confirm karein?")]
    agent, _ = make(db, scratch_settings, script)
    open_call(agent)
    result = agent.handle_turn("Parachute 500 ml ke 10")
    canonical = agent.session.pending_confirmation.readback_text
    assert result.guard_events[0].startswith("REPLY_WITHHELD") and "1706" in result.guard_events[0]
    assert any(e.startswith("READBACK_REPLACED_BY_CANONICAL") for e in result.guard_events)
    assert result.reply == canonical and "1706" not in result.reply and "Rs 176 each" not in result.reply
    assert agent.session.pending_confirmation.delivered


def test_a_verbatim_readback_is_spoken_unchanged(db, scratch_settings):
    script = [*OPENING, call("add_order_item", sku_id="P001", quantity_units=10), call("prepare_order_readback"),
              say_readback()]
    agent, _ = make(db, scratch_settings, script)
    open_call(agent)
    result = agent.handle_turn("Parachute 500 ml ke 10")
    assert result.reply == agent.session.pending_confirmation.readback_text
    assert not [e for e in result.guard_events if e.startswith("READBACK")]


def test_an_invented_price_is_withheld_then_replaced(db, scratch_settings):
    script = [*OPENING, say("Parachute sirf Rs 150 mein milega."), say("Rs 150 hi lagega.")]
    agent, _ = make(db, scratch_settings, script)
    open_call(agent)
    result = agent.handle_turn("Parachute ka rate kya hai?")
    assert [e.split(":")[0] for e in result.guard_events] == ["REPLY_WITHHELD", "REPLY_REPLACED"]
    assert "150" not in result.reply and result.reply == responses.text("check_figure", "Hinglish")


def test_a_retailers_own_figure_may_be_repeated(db, scratch_settings):
    agent, _ = make(db, scratch_settings, [*OPENING, say("Aapne Rs 150 kaha - main check karke batata hoon.")])
    open_call(agent)
    assert agent.handle_turn("Dusre wale Rs 150 mein dete hain").guard_events == []


def test_a_false_confirmation_claim_is_corrected(db, scratch_settings):
    script = [*OPENING, *ADD_P001, say("Aapka order confirm ho gaya hai."),
              say("Order abhi confirm nahi hua hai. Kya main read-back karun?")]
    agent, _ = make(db, scratch_settings, script)
    open_call(agent)
    agent.handle_turn("Parachute 500 ml ke 10")
    result = agent.handle_turn("Theek hai")
    assert result.reply == "Order abhi confirm nahi hua hai. Kya main read-back karun?"
    assert [e.split(":")[0] for e in result.guard_events] == ["REPLY_WITHHELD"]


def test_a_closed_call_takes_no_more_turns(db, scratch_settings):
    agent, provider = make(db, scratch_settings, [*OPENING, call("end_call", reason="COMPLETED"), say("Namaste.")])
    open_call(agent)
    assert agent.handle_turn("Bas, dhanyavaad").ended
    requests = len(provider.requests)
    after = agent.handle_turn("Hello? Ek aur baat")
    assert after.reply == responses.text("call_ended", "Hinglish") and len(provider.requests) == requests


def test_ending_from_outside_cancels_the_draft_and_records_the_call(db, scratch_settings):
    agent, _ = make(db, scratch_settings, [*OPENING, *ADD_P001])
    open_call(agent)
    agent.handle_turn("Parachute 500 ml ke 10")
    order_id = agent.session.active_order_id
    agent.end_call()
    summary = agent.records.call_summary(agent.session.call_id)
    assert (summary.status, summary.outcome) == ("ENDED", "ENDED_WITHOUT_CLOSING")
    assert agent.orders.get_order(order_id).order_status is OrderStatus.CANCELLED


def test_refusals_on_consecutive_turns_end_the_call(db, scratch_settings):
    agent, _ = make(db, scratch_settings, [*OPENING, refuse("cyber"), refuse("cyber")])
    open_call(agent)
    assert not agent.handle_turn("Parachute chahiye").ended
    last = agent.handle_turn("Hello?")
    assert last.ended and last.provider_error == "MODEL_REFUSAL" and last.outcome == "ENDED_WITHOUT_CLOSING"


def test_a_delivered_reply_ends_a_failure_streak(db, scratch_settings):
    script = [*OPENING, ProviderError(ProviderErrorCode.TIMEOUT, "x"), say("Ji, boliye."),
              ProviderError(ProviderErrorCode.TIMEOUT, "x"), say("Ji?")]
    agent, _ = make(db, scratch_settings, script)
    open_call(agent)
    results = [agent.handle_turn(text) for text in ("a", "b", "c", "d")]
    assert [r.provider_error for r in results] == ["TIMEOUT", None, "TIMEOUT", None]
    assert not any(r.ended for r in results)


def test_a_claim_about_a_second_unconfirmed_order_is_withheld(db, scratch_settings):
    script = [*OPENING, call("add_order_item", sku_id="P001", quantity_units=10), call("prepare_order_readback"),
              say_readback(), call("record_confirmation_decision", decision="CONFIRM"), say("Confirm ho gaya."),
              call("add_order_item", sku_id="P010", quantity_units=2), say("Aapka order confirm ho gaya hai."),
              say("Saffola Oats jod diya; yeh naya order abhi confirm nahi hua hai.")]
    agent, _ = make(db, scratch_settings, script)
    open_call(agent)
    agent.handle_turn("Parachute 500 ml ke 10")
    agent.handle_turn("Haan, confirm kijiye")
    result = agent.handle_turn("Aur Saffola Oats 1 kg ke 2")
    assert [e.split(":")[0] for e in result.guard_events] == ["REPLY_WITHHELD"]
    assert result.reply.endswith("abhi confirm nahi hua hai.") and result.order["status"] == "DRAFT"


def test_one_call_at_a_time(db, scratch_settings):
    agent, _ = make(db, scratch_settings, [])
    agent.start_call("R039")
    with pytest.raises(RuntimeError, match="still in progress"):
        agent.start_call("R002")


def test_the_history_records_the_readback_the_backend_spoke(db, scratch_settings):
    script = [*OPENING, call("add_order_item", sku_id="P001", quantity_units=10), call("prepare_order_readback"),
              say("Theek hai.")]
    agent, _ = make(db, scratch_settings, script)
    open_call(agent)
    agent.handle_turn("Parachute 500 ml ke 10")
    note, spoken = agent.session.messages[-2:]
    assert note["role"] == "user" and "operator_note" in note["content"][0]["text"]
    assert spoken["role"] == "assistant" and spoken["content"][0]["text"] == \
        agent.session.pending_confirmation.readback_text

# ---------------------------------------------------------------------- refusal-fallback accounting


def test_fallback_served_responses_are_counted_per_call_and_logged(db, scratch_settings, caplog):
    import dataclasses

    inner = ScriptedProvider([*OPENING, call("end_call", reason="COMPLETED"), say("Dhanyavaad, namaste!")])

    class FallbackServed:
        """Every response comes back as if a refusal fallback had served it."""

        name, model = "fake", "claude-opus-5-5"

        def complete(self, request):
            return dataclasses.replace(inner.complete(request), served_by_fallback=True, model="claude-opus-5",
                                       requested_model="claude-opus-5-5", attempts=2)

    agent = CallAgent(db, scratch_settings, FallbackServed(), agent_settings=AgentSettings(refusal_fallbacks=True))
    with caplog.at_level(logging.INFO, logger="app.agent"):
        open_call(agent)
        assert agent.handle_turn("Bas, dhanyavaad").ended
    assert agent.session.fallback_responses == 6 and agent.session.served_models == {"claude-opus-5": 6}
    assert agent.records.call_summary(agent.session.call_id).status == "ENDED"
    assert 'fallback_responses=6 served_models={"claude-opus-5": 6}' in caplog.text
