"""The call state machine and the per-state tool allowlists (backend-enforced, not prompt-enforced)."""

from __future__ import annotations

import pytest

from app.agent.conversation_state import (
    IDENTIFIED_STATES,
    LIVE_STATES,
    SELLING_STATES,
    TERMINAL_STATES,
    TRANSITIONS,
    ConversationState,
    InvalidStateTransition,
    check_transition,
)
from app.agent.session import CallSession
from app.agent.tools import TOOLS_BY_NAME, tools_allowed_in

S = ConversationState
REQUIRED = {"CALL_STARTED", "IDENTITY_PENDING", "CONSENT_PENDING", "ACTIVE", "ORDER_IN_PROGRESS",
            "AWAITING_CONFIRMATION", "CALLBACK_REQUESTED", "ESCALATED", "DO_NOT_CALL", "CLOSED"}
PERSONALISATION = {"get_retailer_context", "get_recommendations", "evaluate_cross_sell", "get_order_summary"}
ORDER_CHANGES = {"add_order_item", "update_order_item", "remove_order_item", "prepare_order_readback",
                 "record_confirmation_decision", "cancel_draft_order"}


def test_every_required_state_exists_and_every_state_has_a_rule():
    assert REQUIRED <= {s.value for s in S}
    assert set(TRANSITIONS) == set(S)


@pytest.mark.parametrize("current, target", [
    (S.CALL_STARTED, S.ACTIVE),                    # no selling before identity and permission
    (S.IDENTITY_PENDING, S.ACTIVE),                # permission cannot be skipped
    (S.IDENTITY_PENDING, S.ORDER_IN_PROGRESS),
    (S.CONSENT_PENDING, S.ORDER_IN_PROGRESS),
    (S.CONSENT_PENDING, S.AWAITING_CONFIRMATION),
    (S.ACTIVE, S.AWAITING_CONFIRMATION),           # no read-back without an order
    (S.SALES_DECLINED, S.ACTIVE),                  # a refusal to talk is not reversed by the model
    (S.CALLBACK_REQUESTED, S.ACTIVE),
    (S.ESCALATED, S.ACTIVE),                       # a complaint stops the pitch
    (S.ESCALATED, S.ORDER_IN_PROGRESS),
    (S.DO_NOT_CALL, S.ACTIVE),
    (S.DO_NOT_CALL, S.CALLBACK_REQUESTED),         # do-not-call beats callbacks
    (S.CLOSED, S.IDENTITY_PENDING),
    (S.CLOSED, S.ACTIVE),
])
def test_invalid_transitions_are_rejected(current, target):
    with pytest.raises(InvalidStateTransition):
        check_transition(current, target)


def test_terminal_states_only_lead_to_closed():
    assert TRANSITIONS[S.CLOSED] == frozenset()
    assert TRANSITIONS[S.DO_NOT_CALL] == frozenset({S.CLOSED})


def test_do_not_call_and_closing_are_reachable_from_every_live_state():
    for state in LIVE_STATES:
        assert {S.DO_NOT_CALL, S.CLOSED} <= TRANSITIONS[state], state


def test_the_session_refuses_an_invalid_move_and_keeps_its_state():
    session = CallSession(call_id="CALL-1", retailer_id="R039", retailer_name="Anand Stores", distributor_id="D004",
                          preferred_language="Hindi", current_language="Hindi", calling_window="12:00-14:00",
                          system_prompt="", tools=[])
    session.transition(S.IDENTITY_PENDING)
    with pytest.raises(InvalidStateTransition):
        session.transition(S.ACTIVE)
    assert session.state is S.IDENTITY_PENDING


def test_no_personalisation_or_order_tool_before_identity_and_permission():
    for state in (S.CALL_STARTED, S.IDENTITY_PENDING, S.CONSENT_PENDING, S.SALES_DECLINED, S.CALLBACK_REQUESTED,
                  S.ESCALATED, *TERMINAL_STATES):
        assert not (PERSONALISATION | ORDER_CHANGES) & set(tools_allowed_in(state)), state


def test_terminal_states_allow_no_tool_at_all():
    for state in TERMINAL_STATES | {S.CALL_STARTED}:
        assert tools_allowed_in(state) == ()


def test_gate_tools_exist_only_at_their_gate():
    assert {s for s in S if "verify_retailer" in tools_allowed_in(s)} == {S.IDENTITY_PENDING}
    assert {s for s in S if "record_conversation_permission" in tools_allowed_in(s)} == {S.CONSENT_PENDING}
    assert {s for s in S if "record_confirmation_decision" in tools_allowed_in(s)} == {S.AWAITING_CONFIRMATION}


def test_do_not_call_can_be_recorded_in_every_live_state():
    for state in LIVE_STATES:
        assert "record_do_not_call" in tools_allowed_in(state), state


def test_selling_tools_are_limited_to_selling_states():
    for name in PERSONALISATION | ORDER_CHANGES:
        assert TOOLS_BY_NAME[name].allowed_states <= SELLING_STATES, name


def test_identified_states_are_exactly_the_post_identity_states():
    assert IDENTIFIED_STATES == {S.CONSENT_PENDING, S.SALES_DECLINED, S.CALLBACK_REQUESTED, S.ESCALATED,
                                 *SELLING_STATES}
