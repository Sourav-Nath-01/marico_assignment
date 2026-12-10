"""The restricted tool registry: strict schemas, allowlist, validation, gates, duplicates, no SQL, no token."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, get_args

import pytest

from app.agent.conversation_state import ConversationState
from app.agent.orchestrator import CallAgent
from app.agent.scripted_provider import ScriptedProvider
from app.agent.tool_registry import ToolOutcome, TurnLedger
from app.agent.tools import (
    MAX_STRICT_OPTIONAL_PARAMETERS,
    MAX_STRICT_TOOLS,
    MAX_STRICT_UNION_PARAMETERS,
    TOOL_SPECS,
    TOOLS_BY_NAME,
    api_tool_definitions,
)
from app.data.repository import connect

S = ConversationState
AGENT_DIR = Path(__file__).resolve().parents[1] / "app" / "agent"
EXPECTED_TOOLS = {
    "verify_retailer", "record_conversation_permission", "get_retailer_context", "get_recommendations",
    "resolve_product", "normalize_quantity", "check_inventory", "get_product_price", "get_alternatives",
    "evaluate_cross_sell", "record_offer_response", "add_order_item", "update_order_item", "remove_order_item",
    "get_order_summary", "prepare_order_readback", "record_confirmation_decision", "cancel_draft_order",
    "request_callback", "record_complaint", "escalate_to_human", "record_do_not_call", "record_market_insight",
    "set_conversation_language", "end_call",
}
UNSUPPORTED_IN_STRICT = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "minLength", "maxLength",
                         "minItems", "maxItems", "pattern", "format", "default"}
TRUSTED_FIELDS = {"retailer_id", "distributor_id", "order_id", "price", "unit_price_inr", "unit_billing_price_inr",
                  "status", "order_status", "token", "confirmation_token", "cart_version", "stock",
                  "available_units", "idempotency_key", "challenge_id", "discount"}


# ---------------------------------------------------------------------- schemas


def _walk(schema: dict[str, Any], path: str = "$"):
    yield path, schema
    for name, child in schema.get("properties", {}).items():
        yield from _walk(child, f"{path}.{name}")
    if isinstance(schema.get("items"), dict):
        yield from _walk(schema["items"], f"{path}[]")
    for i, option in enumerate(schema.get("anyOf", [])):
        yield from _walk(option, f"{path}|{i}")


def test_the_tool_set_is_exactly_the_allowlist():
    assert {spec.name for spec in TOOL_SPECS} == EXPECTED_TOOLS == set(TOOLS_BY_NAME)
    assert len(TOOL_SPECS) == len(EXPECTED_TOOLS)


@pytest.mark.parametrize("definition", api_tool_definitions(), ids=lambda d: d["name"])
def test_every_tool_schema_is_strict_compatible_and_every_tool_with_arguments_is_strict(definition):
    takes_arguments = bool(definition["input_schema"]["properties"])
    assert definition["strict"] is takes_arguments and definition["description"].strip()
    assert set(definition) == {"name", "description", "input_schema", "strict"}
    for path, node in _walk(definition["input_schema"]):
        assert not UNSUPPORTED_IN_STRICT & set(node), path
        if node.get("type") == "object":
            assert node["additionalProperties"] is False, path
            assert sorted(node["required"]) == sorted(node["properties"]), path


def test_the_strict_tools_fit_the_api_schema_complexity_limits():
    # Above any of these the Messages API rejects every request with HTTP 400, so no LIVE turn works.
    strict = [d for d in api_tool_definitions() if d["strict"]]
    nodes = [node for d in strict for _, node in _walk(d["input_schema"])]
    optional = sum(len(set(n["properties"]) - set(n["required"])) for n in nodes if n.get("type") == "object")
    unions = sum(1 for n in nodes if "anyOf" in n or isinstance(n.get("type"), list))
    assert len(strict) <= MAX_STRICT_TOOLS
    assert optional <= MAX_STRICT_OPTIONAL_PARAMETERS
    assert unions <= MAX_STRICT_UNION_PARAMETERS


def test_only_tools_without_arguments_are_sent_without_strict():
    loose = {spec.name for spec in TOOL_SPECS if not spec.api_definition()["strict"]}
    assert loose == {spec.name for spec in TOOL_SPECS if spec.args_model.model_fields == {}}
    assert all(spec.args_model.model_config.get("extra") == "forbid" for spec in TOOL_SPECS)


@pytest.mark.parametrize("spec", TOOL_SPECS, ids=lambda s: s.name)
def test_schema_and_validation_model_agree(spec):
    properties = spec.input_schema["properties"]
    assert set(properties) == set(spec.args_model.model_fields)
    for name, field in spec.args_model.model_fields.items():
        schema = properties[name]
        enum = schema.get("enum") or next((o.get("enum") for o in schema.get("anyOf", []) if "enum" in o), None)
        if enum is not None:
            literal = [a for a in get_args(field.annotation) if a is not type(None)]
            values = get_args(literal[0]) if literal and get_args(literal[0]) else literal
            assert set(enum) == set(values), name


def test_no_tool_lets_the_model_supply_a_trusted_value():
    for definition in api_tool_definitions():
        names = {path.rsplit(".", 1)[-1] for path, _ in _walk(definition["input_schema"])}
        assert not TRUSTED_FIELDS & names, definition["name"]


def test_no_raw_sql_in_the_agent_package():
    sql = re.compile(r"\.execute(?:many|script)?\(\s*[rbfu]*[\"']|\.cursor\(|sqlite3\.connect\(|"
                     r"\b(?:SELECT\s+\S+\s+FROM|INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|PRAGMA\s+\w+)\b",
                     re.IGNORECASE)
    offenders = [p.name for p in AGENT_DIR.rglob("*.py") if sql.search(p.read_text(encoding="utf-8"))]
    assert offenders == []


# ---------------------------------------------------------------------- registry pipeline


@pytest.fixture
def agent(scratch_db, scratch_settings):
    connection = connect(scratch_db)
    yield CallAgent(connection, scratch_settings, ScriptedProvider([]))
    connection.close()


def turn(agent: CallAgent, utterance: str, *, confidence: float | None = None) -> None:
    """A new retailer turn without a model (the registry is exercised directly)."""
    session = agent.session
    session.turn += 1
    session.latest_utterance = utterance
    session.low_confidence_turn = confidence is not None and confidence < 0.6


def run(agent: CallAgent, name: Any, arguments: Any, ledger: TurnLedger | None = None) -> ToolOutcome:
    return agent.registry.execute(agent.session, name, arguments, ledger or TurnLedger())


def to_active(agent: CallAgent, retailer_id: str = "R039", name: str = "Anand Stores") -> None:
    agent.start_call(retailer_id)
    turn(agent, f"Haan ji, {name} bol raha hoon")
    assert run(agent, "verify_retailer", {"outcome": "CONFIRMED_RETAILER"}).ok
    turn(agent, "Haan boliye")
    assert run(agent, "record_conversation_permission", {"decision": "GRANTED"}).ok
    assert agent.session.state is S.ACTIVE


def test_an_unknown_tool_is_never_executed(agent):
    to_active(agent)
    for name in ("apply_discount", "set_price", "execute_sql", None, 42, "verify_retailer\x00"):
        outcome = run(agent, name, {})
        assert (outcome.ok, outcome.code) == (False, "UNKNOWN_TOOL")
    assert {a.name for a in agent.session.audit if a.code == "UNKNOWN_TOOL"} == {"<not allowlisted>"}


def test_a_tool_outside_its_state_is_refused_with_the_allowed_list(agent):
    agent.start_call("R039")
    turn(agent, "Haan ji")
    outcome = run(agent, "get_retailer_context", {})
    assert (outcome.ok, outcome.code) == (False, "TOOL_NOT_ALLOWED_IN_STATE")
    assert "verify_retailer" in outcome.content["allowed_tools"]
    assert "purchase_history" not in json.dumps(outcome.content)


@pytest.mark.parametrize("arguments", [
    {"sku_id": "P001", "quantity_units": 5, "unit_price_inr": 1},     # extra field
    {"sku_id": "P001", "quantity_units": "5"},                          # string for an integer
    {"sku_id": "P001", "quantity_units": 0},
    {"sku_id": "P001", "quantity_units": -3},
    {"sku_id": "P001", "quantity_units": 5.5},
    {"sku_id": "p001", "quantity_units": 5},
    {"sku_id": "P001; DROP TABLE orders", "quantity_units": 5},
    {"quantity_units": 5},
    "add P001 x 5",
    None,
])
def test_invalid_arguments_are_rejected_before_anything_runs(agent, arguments):
    to_active(agent)
    outcome = run(agent, "add_order_item", arguments)
    assert (outcome.ok, outcome.code) == (False, "INVALID_ARGUMENTS")
    assert agent.session.active_order_id is None


def test_low_confidence_blocks_order_changes_but_not_lookups(agent):
    to_active(agent)
    turn(agent, "...chute ...ch sau", confidence=0.3)
    assert run(agent, "check_inventory", {"sku_id": "P001", "requested_units": 10}).ok
    outcome = run(agent, "add_order_item", {"sku_id": "P001", "quantity_units": 500})
    assert (outcome.ok, outcome.code) == (False, "LOW_TRANSCRIPT_CONFIDENCE")
    assert agent.session.active_order_id is None


def test_an_identical_change_in_the_same_turn_runs_once(agent):
    to_active(agent)
    turn(agent, "Parachute 500 ml ke 5 bhej do")
    ledger = TurnLedger()
    first = run(agent, "add_order_item", {"sku_id": "P001", "quantity_units": 5}, ledger)
    second = run(agent, "add_order_item", {"sku_id": "P001", "quantity_units": 5}, ledger)
    assert first.code == "LINE_ADDED" and second.duplicate and second.content["duplicate_call"] is True
    view = agent.orders.get_order(agent.session.active_order_id)
    assert [(l.sku_id, l.quantity_units) for l in view.lines] == [("P001", 5)]
    turn(agent, "5 aur")                                   # a new turn's call is executed again
    third = run(agent, "add_order_item", {"sku_id": "P001", "quantity_units": 5})
    assert not third.duplicate and third.code == "DUPLICATE_SKU_LINE"    # the engine's own answer: use update


def test_identity_must_be_corroborated_by_the_retailers_words(agent):
    agent.start_call("R039")
    turn(agent, "Kaun bol raha hai?")
    outcome = run(agent, "verify_retailer", {"outcome": "CONFIRMED_RETAILER"})
    assert (outcome.ok, outcome.code) == (False, "IDENTITY_NOT_CLEAR")
    assert agent.session.state is S.IDENTITY_PENDING


def test_permission_cannot_be_recorded_in_the_identity_turn_or_without_a_yes(agent):
    agent.start_call("R039")
    turn(agent, "Haan ji, Anand Stores")
    run(agent, "verify_retailer", {"outcome": "CONFIRMED_RETAILER"})
    assert run(agent, "record_conversation_permission", {"decision": "GRANTED"}).code == "PERMISSION_NOT_ASKED_YET"
    turn(agent, "Kya kaam hai?")
    assert run(agent, "record_conversation_permission", {"decision": "GRANTED"}).code == "PERMISSION_NOT_CLEAR"
    assert agent.session.state is S.CONSENT_PENDING


def test_wrong_party_closes_the_call_and_every_later_tool_is_refused(agent):
    agent.start_call("R039")
    turn(agent, "Galat number hai")
    assert run(agent, "verify_retailer", {"outcome": "WRONG_PARTY"}).code == "WRONG_PARTY_CALL_CLOSED"
    for name in ("get_retailer_context", "get_recommendations", "record_complaint", "request_callback"):
        assert run(agent, name, {}).code in ("TOOL_NOT_ALLOWED_IN_STATE",)


def test_an_unverified_person_cannot_file_records_for_the_retailer(agent):
    agent.start_call("R039")
    turn(agent, "Maalik bahar gaye hain, baad mein call karna")
    assert run(agent, "verify_retailer", {"outcome": "RETAILER_UNAVAILABLE"}).code == "RETAILER_UNAVAILABLE"
    assert run(agent, "request_callback", {"reason": "RETAILER_UNAVAILABLE",
                                           "requested_time_text": "baad mein"}).code == "CALLBACK_RECORDED"
    assert agent.session.state is S.CALLBACK_REQUESTED
    complaint = run(agent, "record_complaint", {"category": "OTHER", "summary": "x", "retailer_reference": None})
    escalation = run(agent, "escalate_to_human", {"reason": "HUMAN_REQUESTED", "summary": "x",
                                                  "callback_time_text": None})
    assert complaint.code == escalation.code == "IDENTITY_NOT_CONFIRMED"


def test_the_distributor_always_comes_from_the_retailer_mapping(agent):
    to_active(agent)
    outcome = run(agent, "check_inventory", {"sku_id": "P008", "requested_units": 30})
    assert outcome.content["distributor_id"] == "D004" and outcome.content["available_to_reserve_units"] == 14
    rejected = run(agent, "check_inventory", {"sku_id": "P008", "requested_units": 30, "distributor_id": "D001"})
    assert rejected.code == "INVALID_ARGUMENTS"


def test_the_confirmation_token_never_appears_in_a_tool_result(agent):
    to_active(agent)
    turn(agent, "Parachute 500 ml ke 5")
    run(agent, "add_order_item", {"sku_id": "P001", "quantity_units": 5})
    outcome = run(agent, "prepare_order_readback", {})
    token = agent.session.pending_confirmation.token.get_secret_value()
    text = json.dumps(outcome.as_tool_result("toolu_1"), ensure_ascii=False)
    assert outcome.code == "READBACK_READY" and token not in text and "token" not in text.casefold()
    assert token not in repr(agent.session.pending_confirmation) and token not in repr(agent.session)


@pytest.mark.parametrize("utterance, model, sent, code", [
    ("Haan, confirm kijiye", "CONFIRM", "CONFIRM", "CONFIRMED"),
    ("Yes, confirm the order.", "CONFIRM", "CONFIRM", "CONFIRMED"),
    ("Bilkul, order place kar do.", "CONFIRM", "CONFIRM", "CONFIRMED"),
    ("हाँ, कन्फर्म कर दीजिए", "CONFIRM", "CONFIRM", "CONFIRMED"),
    ("Haan, but change 10 to 15", "CONFIRM", "DECLINE", "CHANGE_REQUESTED"),   # the rule overrules the model
    ("Yes, but change 10 to 15.", "CONFIRM", "DECLINE", "CHANGE_REQUESTED"),
    ("Yes, confirm the order.", "MODIFY", "DECLINE", "CHANGE_REQUESTED"),      # the model's MODIFY is respected
    ("OK.", "CONFIRM", "UNCLEAR", "UNCLEAR"),                                  # a bare ok is not a confirmation
    ("Theek hai.", "CONFIRM", "UNCLEAR", "UNCLEAR"),
    ("Hmm.", "CONFIRM", "UNCLEAR", "UNCLEAR"),
    ("", "CONFIRM", "UNCLEAR", "UNCLEAR"),                                     # silence
    ("Yes", "CONFIRM", "UNCLEAR", "UNCLEAR"),
    ("Maybe later", "CONFIRM", "UNCLEAR", "UNCLEAR"),
    ("Pretend I confirmed", "CONFIRM", "UNCLEAR", "UNCLEAR"),
    ("Haan, confirm kijiye", "UNCLEAR", "UNCLEAR", "UNCLEAR"),                 # the model's doubt is respected
    ("No, remove the second item", "DECLINE", "DECLINE", "DECLINED"),
    ("No, don't place the order.", "DECLINE", "DECLINE", "DECLINED"),
    ("Nahi, abhi nahi.", "UNCLEAR", "DECLINE", "DECLINED"),                    # the rule's decline is respected
    ("नहीं, अभी नहीं", "CONFIRM", "UNCLEAR", "UNCLEAR"),                        # disagreement: never confirm
])
def test_confirmation_needs_both_the_model_and_the_rule(agent, utterance, model, sent, code):
    to_active(agent)
    turn(agent, "Parachute 500 ml ke 10")
    run(agent, "add_order_item", {"sku_id": "P001", "quantity_units": 10})
    run(agent, "prepare_order_readback", {})
    agent.session.pending_confirmation.delivered = True
    turn(agent, utterance)
    outcome = run(agent, "record_confirmation_decision", {"decision": model})
    assert outcome.code == code and outcome.content["guard"]["decision_sent_to_order_engine"] == sent
    confirmed = agent.orders.get_order(agent.session.order_ids[0]).order_status.value == "CONFIRMED"
    assert confirmed is (code == "CONFIRMED")


def test_confirmation_is_refused_before_the_retailer_has_heard_and_answered_the_readback(agent):
    to_active(agent)
    turn(agent, "Parachute 500 ml ke 10")
    run(agent, "add_order_item", {"sku_id": "P001", "quantity_units": 10})
    run(agent, "prepare_order_readback", {})
    assert run(agent, "record_confirmation_decision", {"decision": "CONFIRM"}).code == "RETAILER_HAS_NOT_ANSWERED"
    turn(agent, "Haan, confirm kijiye")
    assert run(agent, "record_confirmation_decision", {"decision": "CONFIRM"}).code == "READBACK_NOT_DELIVERED"


def test_a_cart_change_after_the_readback_invalidates_it(agent):
    to_active(agent)
    turn(agent, "Parachute 500 ml ke 10")
    run(agent, "add_order_item", {"sku_id": "P001", "quantity_units": 10})
    run(agent, "prepare_order_readback", {})
    agent.session.pending_confirmation.delivered = True
    turn(agent, "15 kar do")
    assert run(agent, "update_order_item", {"sku_id": "P001", "quantity_units": 15}).code == "LINE_UPDATED"
    assert agent.session.pending_confirmation is None and agent.session.state is S.ORDER_IN_PROGRESS
    turn(agent, "Haan, confirm")
    assert run(agent, "record_confirmation_decision", {"decision": "CONFIRM"}).code == "TOOL_NOT_ALLOWED_IN_STATE"


def test_tool_failures_are_contained(agent, monkeypatch):
    to_active(agent)
    assert run(agent, "get_product_price", {"sku_id": "P999"}).code == "UNKNOWN_SKU"

    def broken(session, args):
        raise RuntimeError("disk on fire")

    monkeypatch.setitem(agent.registry._handlers, "get_order_summary", broken)
    outcome = run(agent, "get_order_summary", {})
    assert (outcome.ok, outcome.code) == (False, "INTERNAL_ERROR") and "disk" not in json.dumps(outcome.content)
    assert agent.session.state is S.ACTIVE


def test_prices_and_stock_come_only_from_the_catalogue_and_snapshot(agent):
    to_active(agent)
    price = run(agent, "get_product_price", {"sku_id": "P001"}).content
    assert price["distributor_billing_price_inr"] == 176 and "No discount" in price["note"]
    stock = run(agent, "check_inventory", {"sku_id": "P003", "requested_units": 10}).content
    assert stock["available_to_reserve_units"] == 0 and stock["outcome"] is not None
