"""Localized canonical read-back: deterministic templates rendered only from structured order data."""

from __future__ import annotations

import re
from datetime import date

import pytest

from app.agent.conversation_state import ConversationState
from app.agent.guards import amounts_in, claims_order_confirmed, promises_delivery, promises_discount
from app.agent.orchestrator import CallAgent
from app.agent.readback import (
    CONFIRMATION_QUESTION,
    READBACK_LANGUAGES,
    UnsupportedReadbackLanguage,
    follow_up_question,
    render_readback,
)
from app.agent.scenarios import SCENARIOS_BY_ID, run_scenario
from app.agent.scripted_provider import ScriptedProvider
from app.agent.tool_registry import TurnLedger
from app.data.repository import connect
from app.domain.orders import ReadbackLine, ReadbackSummary

S = ConversationState
UNSUPPORTED = ("Tamil", "Telugu", "Kannada", "Malayalam", "Marathi", "Gujarati", "Bengali", "Assamese", "Odia")


def line(sku, name, pack, unit, qty, price) -> ReadbackLine:
    return ReadbackLine(sku_id=sku, product_name=name, pack_size=pack, selling_unit=unit, quantity_units=qty,
                        unit_billing_price_inr=price, line_total_inr=qty * price)


def summary(*lines: ReadbackLine) -> ReadbackSummary:
    return ReadbackSummary(order_id="ORD-ABC123", retailer_id="R039", retailer_name="Anand Stores",
                           distributor_id="D004", cart_version=3, lines=lines,
                           total_value_inr=sum(l.line_total_inr for l in lines), stock_snapshot_date=date(2026, 11, 20))


MULTI = summary(line("P001", "Parachute Coconut Oil", "500 ml", "piece", 20, 176),
                line("P006", "Saffola Gold", "1 litre", "1-litre pack", 5, 168),
                line("P007", "Saffola Gold", "5 litre", "5-litre pack", 2, 820),
                line("P011", "Saffola Masala Oats", "40 g", "sachet", 1, 16),
                line("P010", "Saffola Oats", "1 kg", "piece", 1, 280))


def numbers(text: str) -> list[int]:
    return [int(n) for n in re.findall(r"\d+", text)]


def figures(text: str) -> list[int]:
    """The numbers of ``text`` without the pack size inside a selling unit ("1-litre pack", "1-लीटर पैक")."""
    return numbers(re.sub(r"\d+-(?:litre|लीटर)", "", text))


@pytest.mark.parametrize("language", READBACK_LANGUAGES)
def test_every_line_keeps_product_pack_quantity_price_and_total_exactly(language):
    text = render_readback(MULTI, language)
    rows = text.splitlines()
    assert len(rows) == 1 + len(MULTI.lines) + 3 and rows[-1] == CONFIRMATION_QUESTION[language]
    assert "ORD-ABC123" in rows[0] and "Anand Stores (R039)" in rows[0] and "D004" in rows[0]
    for n, (row, item) in enumerate(zip(rows[1:], MULTI.lines), start=1):
        # product identity and pack size are catalogue text, never translated
        assert row.startswith(f"{n}. {item.product_name} {item.pack_size} ({item.sku_id}): ")
        # exactly: quantity, billing price per unit, line total - nothing added, dropped or recalculated
        assert figures(row.split("): ", 1)[1]) == [item.quantity_units, item.unit_billing_price_inr,
                                                  item.line_total_inr]
    total_row = rows[1 + len(MULTI.lines)]
    assert numbers(total_row) == [MULTI.total_value_inr] and MULTI.total_value_inr == 3520 + 840 + 1640 + 16 + 280
    assert "2026-11-20" in rows[-2]


def test_the_figures_are_identical_in_every_language():
    sequences = {language: figures(render_readback(MULTI, language)) for language in READBACK_LANGUAGES}
    assert sequences["English"] == sequences["Hindi"] == sequences["Hinglish"]


@pytest.mark.parametrize("language, currency", [("English", "INR "), ("Hindi", "₹"), ("Hinglish", "₹")])
def test_currency_values_are_marked_and_unformatted(language, currency):
    text = render_readback(MULTI, language)
    for item in MULTI.lines:
        assert f"{currency}{item.unit_billing_price_inr}" in text and f"{currency}{item.line_total_inr}" in text
    assert f"{currency}{MULTI.total_value_inr}" in text
    assert "," not in "".join(re.findall(r"\d[\d,.]*\d", text))   # no separators or decimals change a value
    assert amounts_in(text) <= {*(l.unit_billing_price_inr for l in MULTI.lines),
                                *(l.line_total_inr for l in MULTI.lines), MULTI.total_value_inr}


def test_english_quantities_use_singular_and_plural_units():
    text = render_readback(MULTI, "English")
    assert "20 pieces at INR 176 each = INR 3520" in text
    assert "5 1-litre packs at INR 168 each = INR 840" in text
    assert "2 5-litre packs at INR 820 each = INR 1640" in text
    assert "1 sachet at INR 16 each = INR 16" in text and "1 piece at INR 280 each = INR 280" in text


def test_hindi_and_hinglish_lines():
    hindi = render_readback(MULTI, "Hindi")
    assert "1. Parachute Coconut Oil 500 ml (P001): 20 पीस, ₹176 प्रति पीस = ₹3520" in hindi
    assert "2. Saffola Gold 1 litre (P006): 5 1-लीटर पैक, ₹168 प्रति 1-लीटर पैक = ₹840" in hindi
    assert "4. Saffola Masala Oats 40 g (P011): 1 सैशे, ₹16 प्रति सैशे = ₹16" in hindi
    assert "कुल: ₹6296" in hindi and "ऑर्डर ORD-ABC123" in hindi
    hinglish = render_readback(MULTI, "Hinglish")
    assert "1. Parachute Coconut Oil 500 ml (P001): 20 piece, ₹176 per piece = ₹3520" in hinglish
    assert "3. Saffola Gold 5 litre (P007): 2 5-litre pack, ₹820 per 5-litre pack = ₹1640" in hinglish
    assert "Total: ₹6296" in hinglish


@pytest.mark.parametrize("language", READBACK_LANGUAGES)
def test_the_readback_ends_with_an_explicit_confirmation_request_and_passes_the_output_guards(language):
    text = render_readback(MULTI, language)
    question = CONFIRMATION_QUESTION[language]
    assert text.endswith(question)
    assert "confirm" in question.casefold() or "कन्फर्म" in question
    assert not claims_order_confirmed(text) and not promises_discount(text) and not promises_delivery(text)
    follow_up = follow_up_question(language)
    assert not claims_order_confirmed(follow_up) and not promises_discount(follow_up)


def test_every_catalogue_selling_unit_has_a_hindi_word(conn):
    units = {r[0] for r in conn.execute("SELECT DISTINCT selling_unit FROM products")}
    assert units == {"piece", "sachet", "1-litre pack", "5-litre pack"}
    for unit in units:
        item = summary(line("P001", "X", "1 l", unit, 2, 10))
        row = render_readback(item, "Hindi").splitlines()[1]
        assert re.search(r"[ऀ-ॿ]", row.split("): ", 1)[1]), unit


@pytest.mark.parametrize("language", UNSUPPORTED)
def test_unsupported_languages_are_refused_never_substituted(language):
    with pytest.raises(UnsupportedReadbackLanguage, match=language):
        render_readback(MULTI, language)
    with pytest.raises(UnsupportedReadbackLanguage):
        follow_up_question(language)


# ---------------------------------------------------------------------- through the tool registry


@pytest.fixture
def db(scratch_db):
    connection = connect(scratch_db)
    yield connection
    connection.close()


@pytest.fixture
def agent(db, scratch_settings):
    agent = CallAgent(db, scratch_settings, ScriptedProvider([]))
    agent.start_call("R039")
    for words, tool, args in (("Haan ji, Anand Stores bol raha hoon", "verify_retailer",
                               {"outcome": "CONFIRMED_RETAILER"}),
                              ("Haan boliye", "record_conversation_permission", {"decision": "GRANTED"}),
                              ("Parachute 500 ml ke 20, Saffola Gold 1 litre ke 5", "add_order_item",
                               {"sku_id": "P001", "quantity_units": 20})):
        agent.session.turn += 1
        agent.session.latest_utterance = words
        assert agent.registry.execute(agent.session, tool, args, TurnLedger()).ok
    assert agent.registry.execute(agent.session, "add_order_item", {"sku_id": "P006", "quantity_units": 5},
                                  TurnLedger()).ok
    return agent


def tool(agent, name, args=None):
    return agent.registry.execute(agent.session, name, args or {}, TurnLedger())


def active_challenges(db) -> int:
    return db.execute("SELECT COUNT(*) FROM confirmation_challenges WHERE status = 'ACTIVE'").fetchone()[0]


@pytest.mark.parametrize("language", READBACK_LANGUAGES)
def test_the_tool_returns_the_readback_in_the_call_language(agent, language):
    agent.session.switch_language(language, "TEST")
    outcome = tool(agent, "prepare_order_readback")
    pending = agent.session.pending_confirmation
    assert outcome.code == "READBACK_READY" and outcome.content["readback_language"] == language
    assert outcome.content["readback_text"] == pending.readback_text == render_readback(pending.summary, language)
    assert [(l["sku_id"], l["quantity_units"], l["unit_billing_price_inr"], l["line_total_inr"])
            for l in outcome.content["lines"]] == [("P001", 20, 176, 3520), ("P006", 5, 168, 840)]
    assert outcome.content["total_value_inr"] == 4360
    assert ("INR 4360" if language == "English" else "₹4360") in pending.readback_text


def test_an_unsupported_call_language_gets_no_readback_until_a_supported_one_is_agreed(agent, db):
    agent.session.switch_language("Tamil", "TEST")
    outcome = tool(agent, "prepare_order_readback")
    assert outcome.code == "READBACK_LANGUAGE_UNSUPPORTED" and not outcome.ok
    assert "English, Hindi, Hinglish" in outcome.content["message"]
    assert agent.session.pending_confirmation is None and agent.session.state is S.ORDER_IN_PROGRESS
    assert active_challenges(db) == 0
    assert tool(agent, "set_conversation_language", {"language": "Hindi", "reason": "RETAILER_REQUESTED"}).ok
    outcome = tool(agent, "prepare_order_readback")
    assert outcome.code == "READBACK_READY" and outcome.content["readback_language"] == "Hindi"
    assert active_challenges(db) == 1


def test_switching_language_and_reading_back_again_keeps_the_figures(agent, db):
    agent.session.switch_language("Hindi", "TEST")
    hindi = tool(agent, "prepare_order_readback").content["readback_text"]
    agent.session.switch_language("English", "RETAILER_SWITCHED")
    english = tool(agent, "prepare_order_readback").content["readback_text"]
    assert "कुल: ₹4360" in hindi and "Total: INR 4360" in english
    assert figures(hindi) == figures(english)
    assert active_challenges(db) == 1     # the Hindi read-back was superseded, not left open


def test_the_language_switch_scenario_reads_back_in_the_new_language(scratch_db, scratch_settings):
    connection = connect(scratch_db)
    try:
        run = run_scenario(SCENARIOS_BY_ID["CS05"], connection, scratch_settings)
        readback_reply = run.results[3].reply
        assert run.results[3].language == "English"
        assert "Total: INR 2952" in readback_reply and readback_reply.endswith(CONFIRMATION_QUESTION["English"])
        assert run.results[2].language == "Hindi" and run.summary().outcome == "ORDER_CONFIRMED"
    finally:
        connection.close()
