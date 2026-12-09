"""Contract for the future multilingual language layer: proposals are validated, never trusted."""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.domain.quantity import QuantityStatus
from app.domain.quantity_proposal import (
    CANONICAL_UNITS,
    MIN_QUANTITY_CONFIDENCE,
    ProposedQuantity,
    validate_proposed_quantity,
)

S = QuantityStatus


@pytest.fixture
def products(catalogue):
    return lambda *ids: catalogue.select(ids)


def proposal(expression: str, amount: str | None, unit: str | None = None, *, confidence: float = 0.95,
             **extra: object) -> ProposedQuantity:
    return ProposedQuantity(original_expression=expression, language="hi-Latn",
                            amount=None if amount is None else Decimal(amount), unit=unit,
                            confidence=confidence, **extra)


# -- confident readings are validated by the same rules as typed input --------------------


@pytest.mark.parametrize(
    "expression, amount, unit, sku_ids, sku_id, units, confirm",
    [
        ("do darjan", "2", "dozen", ("P001",), "P001", 24, True),
        ("dedh darjan", "1.5", "dozen", ("P001",), "P001", 18, True),
        ("dhai litre", "2.5", "litre", ("P001",), "P001", 5, True),      # 2500 ml / 500 ml
        ("ek kilo", "1", "kg", ("P014",), "P014", 4, True),               # 1000 g / 250 g
        ("das packet", "10", "unit", ("P001",), "P001", 10, False),
        ("paanch", "5", None, ("P011",), "P011", 5, False),
    ],
)
def test_confident_reading_is_normalised(products, expression, amount, unit, sku_ids, sku_id, units, confirm):
    result = validate_proposed_quantity(proposal(expression, amount, unit), products(*sku_ids))
    assert result.status is S.RESOLVED, result.reason
    assert (result.sku_id, result.sellable_units) == (sku_id, units)
    assert result.original_text == expression
    assert result.requested.amount == Decimal(amount) and result.requested.unit == unit
    assert result.retailer_confirmation_required is confirm


def test_pack_size_reading(products):
    reading = proposal("paanch litre wale do", "2", "unit", pack_size="5 litre")
    result = validate_proposed_quantity(reading, products("P006", "P007"))
    assert (result.status, result.sku_id, result.sellable_units) == (S.RESOLVED, "P007", 2)


@pytest.mark.parametrize(
    "expression, amount, unit, sku_ids, status",
    [
        ("dedh packet", "1.5", "unit", ("P001",), S.INVALID_QUANTITY),     # fractional sellable units
        ("teen sau ml", "300", "ml", ("P001",), S.QUANTITY_UNCLEAR),       # 0.6 of a 500 ml pack
        ("ek peti", "1", "case", ("P001",), S.UNIT_UNKNOWN),               # no case-pack data
        ("das litre", "10", "litre", ("P006", "P007"), S.AMBIGUOUS_PACKAGING),
        ("das litre", "10", "litre", ("P006", "P008"), S.AMBIGUOUS_PRODUCT),
        ("ek litre", "1", "litre", ("P009",), S.UNIT_CONFLICT),            # oats are sold by weight
        ("ek darjan", "1", "dozen", ("P006",), S.UNIT_CONFLICT),           # not a piece SKU
        ("zero", "0", "unit", ("P001",), S.INVALID_QUANTITY),
        ("minus do", "-2", "unit", ("P001",), S.INVALID_QUANTITY),
    ],
)
def test_backend_still_validates_a_fully_confident_reading(products, expression, amount, unit, sku_ids, status):
    result = validate_proposed_quantity(proposal(expression, amount, unit, confidence=1.0), products(*sku_ids))
    assert result.status is status, result.reason
    assert result.clarification_required and result.sku_id is None
    assert result.original_text == expression


# -- low confidence and unresolved readings -------------------------------------------------


def test_low_confidence_requires_clarification_and_keeps_the_reading(products):
    result = validate_proposed_quantity(proposal("do darjan", "2", "dozen", confidence=0.6), products("P001"))
    assert result.status is S.QUANTITY_UNCLEAR and result.clarification_required
    assert result.sku_id is None and result.sellable_units is None
    assert "low confidence (0.60 < 0.85)" in result.reason and "'do darjan' as 2 dozen" in result.reason
    assert result.requested.amount == 2 and result.requested.unit == "dozen"  # for the question, not used
    assert result.original_text == "do darjan"


def test_confidence_threshold_is_inclusive_and_configurable(products):
    at = proposal("das", "10", confidence=MIN_QUANTITY_CONFIDENCE)
    assert validate_proposed_quantity(at, products("P001")).status is S.RESOLVED
    assert validate_proposed_quantity(at, products("P001"), min_confidence=0.9).status is S.QUANTITY_UNCLEAR
    with pytest.raises(ValueError):
        validate_proposed_quantity(at, products("P001"), min_confidence=0)


def test_unresolved_proposal_is_quantity_unclear(products):
    reading = proposal("pichli baar jitna", None, confidence=0.9, unresolved_reason="relative to a past order")
    result = validate_proposed_quantity(reading, products("P001"))
    assert result.status is S.QUANTITY_UNCLEAR and result.requested is None
    assert "relative to a past order" in result.reason and result.original_text == "pichli baar jitna"


def test_proposal_without_amount_is_quantity_unclear(products):
    result = validate_proposed_quantity(proposal("thoda aur", None, "unit"), products("P001"))
    assert result.status is S.QUANTITY_UNCLEAR and "no amount" in result.reason


# -- the contract itself ----------------------------------------------------------------------


def test_proposal_has_no_stock_sku_or_order_fields():
    assert set(ProposedQuantity.model_fields) == {
        "original_expression", "language", "amount", "unit", "pack_size", "confidence", "unresolved_reason"}


@pytest.mark.parametrize("field, value", [("stock_available", True), ("order_confirmed", True), ("sku_id", "P001"),
                                          ("in_stock_units", 20), ("rounded_amount", 2)])
def test_language_layer_cannot_assert_stock_sku_or_confirmation(field, value):
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        ProposedQuantity(original_expression="do", amount=Decimal(2), confidence=0.99, **{field: value})


@pytest.mark.parametrize("changes", [{"confidence": 1.2}, {"confidence": -0.1}, {"unit": "darjan"},
                                     {"unit": "peti"}, {"original_expression": ""}])
def test_malformed_proposals_are_rejected(changes):
    data = {"original_expression": "do darjan", "amount": Decimal(2), "unit": "dozen", "confidence": 0.9} | changes
    with pytest.raises(ValidationError):
        ProposedQuantity(**data)


def test_canonical_units_are_all_understood_by_the_normaliser():
    from app.domain.quantity import classify_unit

    assert {u: classify_unit(u) for u in CANONICAL_UNITS} == {
        "unit": "sellable", "sachet": "sachet", "dozen": "dozen", "ml": "measure", "litre": "measure",
        "g": "measure", "kg": "measure", "box": "container", "carton": "container", "case": "container",
        "crate": "container"}


def test_no_llm_or_paid_api_client_is_used_by_the_backend():
    """The business logic never calls an LLM or a paid API.

    Phase 4 added the conversational agent; its Anthropic client lives in exactly
    one module (app/agent/anthropic_provider.py, imported only when the live
    provider is chosen). Phase 5 added the Sarvam speech client, which lives in
    exactly one module (app/voice/sarvam.py, imported only for LIVE calls). Every
    other module - all of the data, domain and service layers included - stays
    free of LLM, speech and HTTP clients.
    """
    app_dir = Path(__file__).resolve().parents[1] / "app"
    allowed = {app_dir / "agent" / "anthropic_provider.py": {"anthropic"},
               app_dir / "voice" / "sarvam.py": {"httpx"}}
    pattern = re.compile(r"^\s*(?:import|from)\s+(anthropic|openai|httpx\d*|requests|aiohttp|google|boto3)\b",
                         re.M)
    offenders = [f"{p.relative_to(app_dir)}: {name}" for p in sorted(app_dir.rglob("*.py"))
                 for name in pattern.findall(p.read_text()) if name not in allowed.get(p, set())]
    assert offenders == []
    for layer in ("data", "domain", "services"):
        for word in ("anthropic", "httpx", "sarvam"):
            assert not any(word in p.read_text().lower() for p in (app_dir / layer).rglob("*.py")), (layer, word)


# -- regardless of confidence: stock is independent, no order is ever confirmed -------------------


def test_full_confidence_says_nothing_about_stock(context_for, products):
    """A confident, valid reading resolves; stock is a separate check against the mapped snapshot."""
    from app.domain.inventory import StockOutcome, check_stock

    result = validate_proposed_quantity(proposal("paanch sau", "500", "unit", confidence=1.0), products("P001"))
    assert (result.status, result.sku_id, result.sellable_units) == (S.RESOLVED, "P001", 500)
    assert not any("stock" in f or "available" in f for f in type(result).model_fields)
    stock = check_stock(context_for("R039"), result.sku_id, result.sellable_units)  # D004 has 110 in the snapshot
    assert stock.outcome is StockOutcome.PARTIAL and stock.fulfilment_guaranteed is False


def test_no_result_can_carry_an_order_confirmation():
    from app.domain.quantity import QuantityResult

    for model in (ProposedQuantity, QuantityResult):
        fields = set(model.model_fields)
        assert not {f for f in fields if "order" in f or f.startswith("confirm") or f.endswith("confirmed")}, model
    # (retailer_confirmation_required asks the retailer to confirm a conversion; it confirms nothing itself.)
