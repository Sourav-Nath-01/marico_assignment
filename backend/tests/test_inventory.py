"""Part 5: inventory engine."""

from __future__ import annotations

import dataclasses
import inspect
from datetime import date

import pytest
from pydantic import ValidationError

from app.domain.errors import DistributorMismatchError, InvalidQuantityError, UnknownSkuError
from app.domain.inventory import SnapshotStockSemantics, StockCheck, StockOutcome, check_stock, classify_stock
from app.services.retailer_intelligence import check_stock_for_retailer


def test_available_stock(context_for):
    result = check_stock(context_for("R039"), "P001", 10)  # D004 has 110
    assert result.outcome is StockOutcome.AVAILABLE_IN_SNAPSHOT and result.can_fulfil_against_snapshot
    assert (result.retailer_id, result.distributor_id, result.sku_id) == ("R039", "D004", "P001")
    assert (result.requested_units, result.available_in_snapshot_units, result.shortfall_units) == (10, 110, 0)
    assert result.requires_retailer_decision is False
    assert "not a reservation and does not guarantee fulfilment" in result.message


def test_request_exactly_equal_to_stock(context_for):
    result = check_stock(context_for("R039"), "P001", 110)
    assert result.outcome is StockOutcome.AVAILABLE_IN_SNAPSHOT and result.can_fulfil_against_snapshot


def test_request_above_stock_is_partial_and_never_replaced(context_for):
    result = check_stock(context_for("R039"), "P001", 111)
    assert result.outcome is StockOutcome.PARTIAL and not result.can_fulfil_against_snapshot
    assert result.requested_units == 111  # the request is not rewritten to fit
    assert (result.available_in_snapshot_units, result.shortfall_units) == (110, 1)
    assert result.requires_retailer_decision
    assert "ask the retailer whether to take 110" in result.message


def test_zero_stock_is_out_of_stock(context_for):
    result = check_stock(context_for("R041"), "P006", 1)  # D005 has 0 Saffola Gold
    assert result.outcome is StockOutcome.OUT_OF_STOCK and result.available_in_snapshot_units == 0
    assert result.requires_retailer_decision


def test_stock_comes_from_the_mapped_distributor_only(conn, settings, context_for):
    # R041 is mapped to D005 (0 x P007); D009 has 28 x P007. The answer must be D005's.
    assert context_for("R081").distributor_stock.for_sku("P007").snapshot_available_units == 28  # a D009 retailer
    result = check_stock_for_retailer(conn, "R041", "P007", 2, settings)
    assert result.distributor_id == "D005" and result.outcome is StockOutcome.OUT_OF_STOCK


def test_caller_cannot_supply_a_distributor(conn, settings):
    assert "distributor" not in " ".join(inspect.signature(check_stock).parameters)
    with pytest.raises(DistributorMismatchError, match="mapped to D005"):
        check_stock_for_retailer(conn, "R041", "P007", 2, settings, claimed_distributor_id="D009")
    confirmed = check_stock_for_retailer(conn, "R041", "P007", 2, settings, claimed_distributor_id="D005")
    assert confirmed.distributor_id == "D005"


@pytest.mark.parametrize("business_date, age", [(date(2026, 11, 20), 0), (date(2026, 12, 7), 17), (date(2026, 12, 8), 18)])
def test_snapshot_age_is_disclosed(context_for, business_date, age):
    result = check_stock(context_for("R039", business_date), "P001", 5)
    assert result.snapshot_date == date(2026, 11, 20)
    assert result.inventory_age_days == age
    assert result.stock_basis == "synthetic_distributor_snapshot"
    assert "snapshot of 2026-11-20" in result.disclosure
    assert f"{age} day" in result.disclosure
    assert "not live stock" in result.disclosure
    assert "real-time" not in result.disclosure.lower()


@pytest.mark.parametrize("bad", [0, -1, 1.5, True, "5", None])
def test_invalid_requested_quantities_are_rejected(context_for, bad):
    with pytest.raises(InvalidQuantityError):
        check_stock(context_for("R039"), "P001", bad)  # type: ignore[arg-type]


def test_unknown_sku_is_rejected(conn, settings):
    with pytest.raises(UnknownSkuError):
        check_stock_for_retailer(conn, "R039", "P999", 1, settings)


def test_classify_stock_rule():
    assert classify_stock(5, 5) is StockOutcome.AVAILABLE_IN_SNAPSHOT
    assert classify_stock(6, 5) is StockOutcome.PARTIAL
    assert classify_stock(1, 0) is StockOutcome.OUT_OF_STOCK
    with pytest.raises(ValueError):
        classify_stock(1, -1)


def test_stock_checks_reserve_and_deduct_nothing(scratch_db, scratch_settings, dump):
    from app.data.repository import connect

    before = dump(scratch_db)
    connection = connect(scratch_db)
    try:
        for units in (1, 110, 500):
            check_stock_for_retailer(connection, "R039", "P001", units, scratch_settings)
    finally:
        connection.close()
    assert dump(scratch_db) == before


def test_business_date_comes_from_settings(conn, settings):
    later = dataclasses.replace(settings, business_date=date(2026, 12, 8))
    assert check_stock_for_retailer(conn, "R039", "P001", 1, later).business_date == date(2026, 12, 8)


# -- snapshot semantics: never live, never reserved, never a guarantee --------------------------


@pytest.mark.parametrize("retailer_id, sku_id, units, outcome", [
    ("R039", "P001", 10, StockOutcome.AVAILABLE_IN_SNAPSHOT),
    ("R039", "P001", 111, StockOutcome.PARTIAL),
    ("R041", "P006", 1, StockOutcome.OUT_OF_STOCK),
])
def test_every_stock_check_exposes_snapshot_semantics(context_for, retailer_id, sku_id, units, outcome):
    result = check_stock(context_for(retailer_id, date(2026, 12, 8)), sku_id, units)
    assert result.outcome is outcome
    assert isinstance(result, SnapshotStockSemantics)
    assert result.is_live_inventory is False
    assert result.is_reserved is False
    assert result.fulfilment_guaranteed is False
    assert result.requires_order_time_revalidation is True
    assert (result.snapshot_date, result.inventory_age_days) == (date(2026, 11, 20), 18)
    dumped = result.model_dump()
    for key in ("is_live_inventory", "is_reserved", "fulfilment_guaranteed", "snapshot_date", "inventory_age_days",
                "available_in_snapshot_units", "can_fulfil_against_snapshot"):
        assert key in dumped  # visible to any consumer of the serialised result


@pytest.mark.parametrize("field, claim", [("is_live_inventory", True), ("is_reserved", True),
                                          ("fulfilment_guaranteed", True), ("requires_order_time_revalidation", False),
                                          ("stock_basis", "live_inventory")])
def test_a_stock_check_cannot_claim_live_reserved_or_guaranteed_stock(context_for, field, claim):
    data = check_stock(context_for("R039"), "P001", 10).model_dump(
        exclude={"can_fulfil_against_snapshot", "shortfall_units", "requires_retailer_decision", "message"})
    StockCheck.model_validate(data)  # the real result is valid
    with pytest.raises(ValidationError) as excinfo:
        StockCheck.model_validate({**data, field: claim})
    assert [e["loc"] for e in excinfo.value.errors()] == [(field,)]


def test_snapshot_names_replace_the_old_ambiguous_names():
    assert [o.name for o in StockOutcome] == ["AVAILABLE_IN_SNAPSHOT", "PARTIAL", "OUT_OF_STOCK"]
    fields = set(StockCheck.model_fields) | set(StockCheck.model_computed_fields)
    assert {"available_in_snapshot_units", "can_fulfil_against_snapshot"} <= fields
    assert not {"available", "available_snapshot_units", "can_fulfil_requested"} & fields
