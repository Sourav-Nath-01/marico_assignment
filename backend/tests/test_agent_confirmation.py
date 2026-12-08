"""Strict order confirmation: explicit-only CONFIRM, MODIFY/DECLINE void the read-back token,
UNCLEAR keeps it and gets an explicit follow-up question (English, Hindi, Hinglish)."""

from __future__ import annotations

import pytest

from app.agent.conversation_state import ConversationState
from app.agent.orchestrator import CallAgent
from app.agent.readback import follow_up_question
from app.agent.scripted_provider import ScriptedProvider, call, say, say_follow_up, say_readback
from app.agent.tool_registry import ToolOutcome, TurnLedger
from app.data.repository import connect
from app.domain.orders import ConfirmationDecision, ConfirmationRequest

S = ConversationState


@pytest.fixture
def db(scratch_db):
    connection = connect(scratch_db)
    yield connection
    connection.close()


# ---------------------------------------------------------------------- registry level


def turn(agent: CallAgent, utterance: str) -> None:
    agent.session.turn += 1
    agent.session.latest_utterance = utterance
    agent.session.low_confidence_turn = False


def run(agent: CallAgent, name: str, arguments: dict) -> ToolOutcome:
    return agent.registry.execute(agent.session, name, arguments, TurnLedger())


def awaiting_confirmation(db, settings, quantity: int = 10) -> tuple[CallAgent, str]:
    """A call with a delivered read-back for P001 x ``quantity``; returns the agent and the raw token."""
    agent = CallAgent(db, settings, ScriptedProvider([]))
    agent.start_call("R039")
    turn(agent, "Haan ji, Anand Stores bol raha hoon")
    run(agent, "verify_retailer", {"outcome": "CONFIRMED_RETAILER"})
    turn(agent, "Haan boliye")
    run(agent, "record_conversation_permission", {"decision": "GRANTED"})
    turn(agent, f"Parachute 500 ml ke {quantity}")
    run(agent, "add_order_item", {"sku_id": "P001", "quantity_units": quantity})
    assert run(agent, "prepare_order_readback", {}).code == "READBACK_READY"
    agent.session.pending_confirmation.delivered = True
    return agent, agent.session.pending_confirmation.token.get_secret_value()


def challenge_statuses(db, order_id: str) -> list[str]:
    return [r[0] for r in db.execute("SELECT status FROM confirmation_challenges WHERE order_id = ? "
                                     "ORDER BY created_at, rowid", (order_id,))]


def replay_old_token(agent: CallAgent, order_id: str, token: str, cart_version: int = 1):
    return agent.orders.confirm(ConfirmationRequest(
        order_id=order_id, retailer_id="R039", cart_version=cart_version, decision=ConfirmationDecision.CONFIRM,
        confirmation_token=token, idempotency_key="replay-of-the-old-token"))


@pytest.mark.parametrize("utterance", ["Yes, but change 10 to 15.", "Haan, but change 10 to 15",
                                       "हाँ, लेकिन 10 की जगह 15 कर दीजिए"])
def test_a_change_request_voids_the_readback_token_and_goes_through_the_cart(db, scratch_settings, utterance):
    agent, old_token = awaiting_confirmation(db, scratch_settings)
    order_id = agent.session.active_order_id
    turn(agent, utterance)
    outcome = run(agent, "record_confirmation_decision", {"decision": "CONFIRM"})   # the model is wrong
    assert outcome.code == "CHANGE_REQUESTED" and outcome.content["guard"]["decision"] == "MODIFY"
    assert outcome.content["guard"]["decision_sent_to_order_engine"] == "DECLINE"
    assert agent.session.pending_confirmation is None and agent.session.state is S.ORDER_IN_PROGRESS
    assert agent.orders.get_order(order_id).order_status.value == "DRAFT"
    assert challenge_statuses(db, order_id) == ["DECLINED"]
    replay = replay_old_token(agent, order_id, old_token)
    assert not replay.confirmed and agent.orders.get_order(order_id).order_status.value == "DRAFT"
    # the normal cart flow: change, fresh read-back, explicit confirmation
    assert run(agent, "update_order_item", {"sku_id": "P001", "quantity_units": 15}).code == "LINE_UPDATED"
    assert run(agent, "prepare_order_readback", {}).code == "READBACK_READY"
    agent.session.pending_confirmation.delivered = True
    assert agent.session.pending_confirmation.token.get_secret_value() != old_token
    turn(agent, "Haan, confirm kar dijiye.")
    assert run(agent, "record_confirmation_decision", {"decision": "CONFIRM"}).code == "CONFIRMED"
    order = agent.orders.get_order(order_id)
    assert order.order_status.value == "CONFIRMED" and [(l.sku_id, l.quantity_units) for l in order.lines] == \
        [("P001", 15)] and order.cart_version == 2
    assert challenge_statuses(db, order_id) == ["DECLINED", "CONSUMED"]


@pytest.mark.parametrize("utterance, model", [("No, don't place the order.", "DECLINE"),
                                              ("Nahi, abhi nahi.", "UNCLEAR"), ("नहीं, अभी नहीं", "DECLINE")])
def test_a_decline_voids_the_readback_token(db, scratch_settings, utterance, model):
    agent, old_token = awaiting_confirmation(db, scratch_settings)
    order_id = agent.session.active_order_id
    turn(agent, utterance)
    outcome = run(agent, "record_confirmation_decision", {"decision": model})
    assert outcome.code == "DECLINED" and agent.session.pending_confirmation is None
    assert agent.session.state is S.ORDER_IN_PROGRESS and challenge_statuses(db, order_id) == ["DECLINED"]
    assert not replay_old_token(agent, order_id, old_token).confirmed


def test_a_cart_change_without_a_recorded_answer_also_voids_the_token(db, scratch_settings):
    agent, old_token = awaiting_confirmation(db, scratch_settings)
    order_id = agent.session.active_order_id
    turn(agent, "15 kar do")
    assert run(agent, "update_order_item", {"sku_id": "P001", "quantity_units": 15}).code == "LINE_UPDATED"
    assert agent.session.pending_confirmation is None and challenge_statuses(db, order_id) == ["INVALIDATED"]
    assert not replay_old_token(agent, order_id, old_token).confirmed
    assert not replay_old_token(agent, order_id, old_token, cart_version=2).confirmed


@pytest.mark.parametrize("utterance", ["OK.", "Theek hai.", "Hmm.", "Maybe later.", "", "Yes", "ठीक है", "हाँ"])
def test_an_unclear_answer_keeps_the_readback_and_confirms_nothing(db, scratch_settings, utterance):
    agent, token = awaiting_confirmation(db, scratch_settings)
    order_id = agent.session.active_order_id
    turn(agent, utterance)
    outcome = run(agent, "record_confirmation_decision", {"decision": "CONFIRM"})
    assert outcome.code == "UNCLEAR" and outcome.content["guard"]["decision_sent_to_order_engine"] == "UNCLEAR"
    assert outcome.content["follow_up_question"] == follow_up_question(agent.session.current_language)
    assert agent.session.state is S.AWAITING_CONFIRMATION and challenge_statuses(db, order_id) == ["ACTIVE"]
    assert agent.session.pending_confirmation.token.get_secret_value() == token
    assert agent.orders.get_order(order_id).order_status.value == "AWAITING_CONFIRMATION"


# ---------------------------------------------------------------------- whole turns (orchestrator)


OPENING = [call("verify_retailer", outcome="CONFIRMED_RETAILER"), say("Kya do minute baat kar sakte hain?"),
           call("record_conversation_permission", decision="GRANTED"), say("Boliye, kya chahiye?")]
READBACK = [call("add_order_item", sku_id="P001", quantity_units=10), call("prepare_order_readback"), say_readback()]

LANGUAGES = {
    # language: (identity, permission, order, unclear answer, explicit confirmation)
    "English": ("Yes, this is Anand Stores speaking.", "Yes, go ahead, I have two minutes.",
                "Please send me 10 Parachute 500 ml.", "OK.", "Yes, confirm the order."),
    "Hindi": ("हाँ जी, आनंद स्टोर्स से बोल रहा हूँ।", "हाँ, बताइए।", "पैराशूट 500 ml के 10 पीस भेज दीजिए।",
              "ठीक है", "हाँ, कन्फर्म कर दीजिए"),
    "Hinglish": ("Haan ji, Anand Stores bol raha hoon.", "Haan boliye, do minute hai.",
                 "Parachute 500 ml ke 10 piece bhej do.", "Theek hai.", "Haan, confirm kar dijiye."),
}


def play(db, settings, language: str, answer_step) -> tuple[CallAgent, object]:
    identity, permission, order, unclear, _ = LANGUAGES[language]
    script = [*OPENING, *READBACK, call("record_confirmation_decision", decision="CONFIRM"), answer_step,
              call("record_confirmation_decision", decision="CONFIRM"), say("Done.")]
    agent = CallAgent(db, settings, ScriptedProvider(script))
    agent.start_call("R039")
    agent.handle_turn(identity)
    agent.handle_turn(permission)
    agent.session.switch_language(language, "TEST")
    readback = agent.handle_turn(order)
    assert agent.session.pending_confirmation.readback_language == language
    assert readback.reply == agent.session.pending_confirmation.readback_text
    return agent, agent.handle_turn(unclear)


@pytest.mark.parametrize("language", ["English", "Hindi", "Hinglish"])
def test_after_an_unclear_answer_the_backend_asks_the_explicit_follow_up(db, scratch_settings, language):
    agent, result = play(db, scratch_settings, language, say("Hmm, theek."))   # the model forgets to ask
    question = follow_up_question(language)
    assert "CONFIRMATION_FOLLOW_UP_ADDED" in result.guard_events and result.reply.endswith(question)
    assert result.state is S.AWAITING_CONFIRMATION and result.order["status"] == "AWAITING_CONFIRMATION"
    assert agent.session.messages[-1] == {"role": "assistant", "content": [{"type": "text", "text": question}]}
    confirmed = agent.handle_turn(LANGUAGES[language][4])
    assert confirmed.order["status"] == "CONFIRMED"


@pytest.mark.parametrize("language", ["English", "Hindi", "Hinglish"])
def test_a_follow_up_the_model_already_asked_is_not_repeated(db, scratch_settings, language):
    _, result = play(db, scratch_settings, language, say_follow_up())
    assert result.reply == follow_up_question(language) and "CONFIRMATION_FOLLOW_UP_ADDED" not in result.guard_events


def _after_readback(db, settings, model_reply: str) -> CallAgent:
    agent = CallAgent(db, settings, ScriptedProvider([*OPENING, *READBACK, say(model_reply)]))
    agent.start_call("R039")
    agent.handle_turn("Haan ji, Anand Stores bol raha hoon.")
    agent.handle_turn("Haan boliye, do minute hai.")
    agent.handle_turn("Parachute 500 ml ke 10 piece bhej do.")
    return agent


@pytest.mark.parametrize("utterance", ["", "Hmm.", "OK."])
def test_silence_or_an_acknowledgement_without_a_recorded_answer_gets_the_follow_up(db, scratch_settings, utterance):
    agent = _after_readback(db, scratch_settings, "Kya aap mujhe sun pa rahe hain?")
    result = agent.handle_turn(utterance)
    question = follow_up_question(agent.session.current_language)
    assert result.reply == f"Kya aap mujhe sun pa rahe hain?\n{question}"
    assert result.state is S.AWAITING_CONFIRMATION and result.order["status"] == "AWAITING_CONFIRMATION"


def test_a_question_about_the_order_is_answered_without_a_follow_up(db, scratch_settings):
    agent = _after_readback(db, scratch_settings, "Total ₹1760 hai.")
    result = agent.handle_turn("Kitna hua total?")
    assert result.reply == "Total ₹1760 hai." and "CONFIRMATION_FOLLOW_UP_ADDED" not in result.guard_events


def test_the_follow_up_stays_in_the_readback_language_when_the_call_moves_to_an_unsupported_one(db, scratch_settings):
    agent = _after_readback(db, scratch_settings, "சரி.")
    readback_language = agent.session.pending_confirmation.readback_language
    agent.session.switch_language("Tamil", "TEST")
    result = agent.handle_turn("சரி")
    assert result.reply.endswith(follow_up_question(readback_language))
