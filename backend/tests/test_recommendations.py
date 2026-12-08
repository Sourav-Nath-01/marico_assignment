"""Part 7 and Part 8 (alternatives): recommendation engine."""

from __future__ import annotations

import dataclasses
import re
from datetime import date

import pytest
from context_builders import rebuild, with_all_stock, with_history, with_product, with_stock

from app.data.repository import connect, list_distributor_inventory
from app.domain.inventory import SHARED_STOCK_NOTE
from app.domain.alternatives import AlternativeStatus, find_pack_alternatives
from app.domain.recommendations import (
    MAX_PRIMARY_SUGGESTIONS,
    ExclusionReason,
    RecommendationStatus,
    cycle_quantity,
    rank_replenishment,
    recommend,
    replenishment_pressure,
    suggested_quantity,
)
from app.services.retailer_intelligence import load_retailer_context, recommend_for_retailer

DATES = (date(2026, 11, 20), date(2026, 12, 7), date(2026, 12, 8))
ALL_RETAILERS = [f"R{i:03d}" for i in range(1, 101)]


# -- formulas ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "average, frequency, expected",
    [(17, 11, 7), (14, 11, 6), (11, 11, 5), (30, 30, 30), (15, 2, 1), (16, 2, 2), (1, 1, 1), (35, 33, 39), (0, 20, 0)],
)
def test_cycle_quantity_is_ceil_of_monthly_rate_times_cycle(average, frequency, expected):
    assert cycle_quantity(average, frequency) == expected


def test_suggested_quantity_applies_moq_then_stock_cap():
    assert suggested_quantity(7, 1, 100) == 7     # within stock
    assert suggested_quantity(7, 1, 4) == 4       # capped at snapshot stock
    assert suggested_quantity(2, 5, 100) == 5     # raised to MOQ
    assert suggested_quantity(7, 5, 3) is None    # stock cannot cover the MOQ
    assert suggested_quantity(7, 1, 0) is None


def test_pressure_is_exact():
    assert replenishment_pressure(44, 11) == 4
    assert replenishment_pressure(1, 3) * 3 == 1  # a Fraction: no float rounding in ranking
    with pytest.raises(ValueError):
        replenishment_pressure(5, 0)


# -- R039: the worked example -------------------------------------------------------------


def test_due_retailer_gets_three_ranked_suggestions(context_for, catalogue):
    response = recommend(context_for("R039"), catalogue)
    assert response.status is RecommendationStatus.READY and response.agent_ready
    assert [(s.rank, s.sku_id, s.suggested_quantity_units, s.estimated_line_value_inr) for s in response.suggestions] == [
        (1, "P010", 7, 1960), (2, "P020", 7, 1400), (3, "P002", 6, 504)]
    assert response.estimated_total_inr == 3864
    assert response.further_eligible_sku_ids == ("P016", "P005", "P015", "P001", "P017", "P009", "P004")
    first = response.suggestions[0]
    assert (first.retailer_id, first.distributor_id, first.display_name) == ("R039", "D004", "Saffola Oats 1 kg")
    assert (first.last_order_quantity_units, first.average_monthly_quantity_units) == (14, 17)
    assert (first.days_since_last_order, first.purchase_frequency_days, first.replenishment_pressure) == (44, 11, 4.0)
    assert (first.cycle_quantity_units, first.available_in_snapshot_units,
            first.unit_billing_price_inr) == (7, 129, 280)
    assert first.snapshot_date == date(2026, 11, 20) and not first.capped_by_stock
    assert "ceil(17 x 11 / 30) = 7" in first.explanation
    assert "not a statement about the retailer's current shelf stock" in first.explanation


def test_non_due_retailer_gets_due_information_not_a_pitch(context_for, catalogue):
    response = recommend(context_for("R002"), catalogue)
    assert response.status is RecommendationStatus.NOT_DUE and not response.agent_ready
    assert response.due is not None and not response.due.is_due
    assert response.suggestions == () and response.cross_sell is None and response.excluded == ()
    assert "due on 2026-12-01" in response.message


def test_business_date_moves_a_retailer_into_due(context_for, catalogue):
    assert recommend(context_for("R002"), catalogue).status is RecommendationStatus.NOT_DUE
    assert recommend(context_for("R002", date(2026, 12, 1)), catalogue).status is RecommendationStatus.READY


# -- stock --------------------------------------------------------------------------------


def test_out_of_stock_usual_products_are_excluded_with_pack_alternatives(context_for, catalogue):
    response = recommend(context_for("R031"), catalogue)  # D004 has 0 of P003, P011, P013
    assert response.status is RecommendationStatus.READY
    excluded = {e.sku_id: e.reason for e in response.excluded}
    assert excluded == {"P003": ExclusionReason.OUT_OF_STOCK, "P011": ExclusionReason.OUT_OF_STOCK,
                        "P013": ExclusionReason.OUT_OF_STOCK}
    assert not {s.sku_id for s in response.suggestions} & set(excluded)
    alternatives = {a.original_sku_id: a for a in response.out_of_stock_alternatives}
    p003 = alternatives["P003"]  # Parachute Coconut Oil 1 litre -> other packs of the same oil
    assert p003.status is AlternativeStatus.ALTERNATIVES_AVAILABLE_IN_SNAPSHOT and p003.requires_retailer_approval
    assert [(o.sku_id, o.available_in_snapshot_units, o.retailer_has_purchase_history) for o in p003.options] == [
        ("P002", 19, False), ("P001", 110, True)]
    assert alternatives["P013"].options[0].sku_id == "P012"  # Livon Serum 50 ml -> 100 ml
    assert alternatives["P011"].status is AlternativeStatus.NO_ALTERNATIVE  # Masala Oats has one pack only
    assert "no substitute product is proposed" in alternatives["P011"].reason


def test_alternatives_stay_within_the_same_product(catalogue, context_for):
    ctx = context_for("R041")  # D005: P006 and P007 both 0
    result = find_pack_alternatives(catalogue.require("P007"), catalogue, ctx.distributor_stock)
    assert result.status is AlternativeStatus.NO_ALTERNATIVE  # Saffola Active (P008) is never offered
    assert result.options == ()


def test_partial_stock_caps_the_suggestion(context_for, catalogue):
    ranked, _ = rank_replenishment(context_for("R084"), catalogue)  # P009: cycle 5, D009 snapshot 4
    p009 = next(s for s in ranked if s.sku_id == "P009")
    assert (p009.cycle_quantity_units, p009.available_in_snapshot_units, p009.suggested_quantity_units) == (5, 4, 4)
    assert p009.capped_by_stock and "Capped at the 4 units" in p009.explanation
    capped = recommend(with_stock(context_for("R039"), "P010", 3), catalogue).suggestions[0]
    assert (capped.sku_id, capped.suggested_quantity_units, capped.capped_by_stock) == ("P010", 3, True)


def test_zero_demand_is_excluded(context_for, catalogue):
    ctx = with_history(context_for("R039"), "P010", average_monthly_quantity_units=0)
    response = recommend(ctx, catalogue)
    assert [s.sku_id for s in response.suggestions] == ["P020", "P002", "P016"]
    assert {e.sku_id: e.reason for e in response.excluded} == {"P010": ExclusionReason.ZERO_DEMAND}


def test_stock_below_moq_is_excluded(context_for, catalogue):
    strict = with_product(catalogue, "P010", moq_units=200)  # D004 has 129
    response = recommend(context_for("R039"), strict)
    assert {e.sku_id: e.reason for e in response.excluded} == {"P010": ExclusionReason.INSUFFICIENT_STOCK_FOR_MOQ}
    raised = recommend(context_for("R039"), with_product(catalogue, "P010", moq_units=20)).suggestions[0]
    assert (raised.sku_id, raised.suggested_quantity_units, raised.raised_to_moq) == ("P010", 20, True)


def test_due_retailer_with_nothing_in_stock_is_not_agent_ready(context_for, catalogue):
    response = recommend(with_all_stock(context_for("R039"), 0), catalogue)
    assert response.status is RecommendationStatus.NO_ELIGIBLE_SKUS and not response.agent_ready
    assert response.suggestions == () and len(response.excluded) == 10
    assert all(a.status is AlternativeStatus.NO_ALTERNATIVE for a in response.out_of_stock_alternatives)


# -- determinism ------------------------------------------------------------------------


def test_ties_are_broken_by_demand_then_sku_id(context_for, catalogue):
    ctx = context_for("R039")
    same_day = ctx.purchase_history.for_sku("P010").last_order_date
    tied = with_history(with_history(ctx, "P020", last_order_date=same_day), "P001", last_order_date=same_day)
    # P010 avg 17, P020 avg 18, P001 avg 17 -> P020 first, then P001 before P010 by SKU ID.
    assert [s.sku_id for s in recommend(tied, catalogue).suggestions] == ["P020", "P001", "P010"]


def test_input_order_does_not_change_the_result(context_for, catalogue):
    ctx = context_for("R039", date(2026, 12, 8))
    shuffled = rebuild(ctx, history=tuple(reversed(ctx.purchase_history.records)),
                       stock=tuple(reversed(ctx.distributor_stock.records)))
    assert recommend(shuffled, catalogue) == recommend(ctx, catalogue)


def test_repeated_executions_give_identical_results(loaded_db, settings):
    outputs = []
    for _ in range(3):
        connection = connect(loaded_db)
        try:
            outputs.append([recommend_for_retailer(connection, rid, settings).model_dump_json()
                            for rid in ("R039", "R031", "R084", "R002", "R001")])
        finally:
            connection.close()
    assert outputs[0] == outputs[1] == outputs[2]


# -- invariants over the whole dataset ----------------------------------------------------


FORBIDDEN_CLAIMS = re.compile(
    r"real[- ]time|currently has|has run out|is running low|regularly buys|always buys|your shelf|in your shop",
    re.IGNORECASE)


@pytest.mark.parametrize("business_date", DATES)
def test_recommendation_invariants_hold_for_every_retailer(conn, settings, catalogue, business_date):
    s = dataclasses.replace(settings, business_date=business_date)
    ready = 0
    for rid in ALL_RETAILERS:
        ctx = load_retailer_context(conn, rid, s)
        response = recommend(ctx, catalogue)
        history = {r.sku_id: r for r in ctx.purchase_history.records}
        if ctx.do_not_call:
            assert response.status is RecommendationStatus.BLOCKED_DO_NOT_CALL
            continue
        assert (response.status is RecommendationStatus.NOT_DUE) == (not response.due.is_due)
        ready += response.status is RecommendationStatus.READY
        assert len(response.suggestions) <= MAX_PRIMARY_SUGGESTIONS
        pressures = [s.replenishment_pressure for s in response.suggestions]
        assert pressures == sorted(pressures, reverse=True)
        for sug in response.suggestions:
            record, stock = history[sug.sku_id], ctx.distributor_stock.for_sku(sug.sku_id)
            product = catalogue.require(sug.sku_id)
            assert sug.distributor_id == ctx.retailer.distributor_id
            assert sug.cycle_quantity_units == cycle_quantity(record.average_monthly_quantity_units,
                                                              ctx.purchase_frequency_days)
            assert product.moq_units <= sug.suggested_quantity_units <= stock.snapshot_available_units
            assert sug.estimated_line_value_inr == product.distributor_billing_price_inr * sug.suggested_quantity_units
            assert sug.replenishment_pressure >= 1  # a due retailer's every SKU is at least one cycle old
        text = " ".join([response.message, *(s.explanation for s in response.suggestions),
                         *(a.reason for a in response.out_of_stock_alternatives),
                         response.cross_sell.reason if response.cross_sell else ""])
        assert not FORBIDDEN_CLAIMS.search(text), (rid, FORBIDDEN_CLAIMS.search(text))
        if response.status is not RecommendationStatus.NOT_DUE:
            assert any("not live stock" in d for d in response.disclaimers)
            assert SHARED_STOCK_NOTE in response.disclaimers
        for sug in response.suggestions:
            _assert_states_snapshot_semantics(sug)
    assert ready > 0


# -- stock semantics: snapshot, shared, never reserved -------------------------------------


def _assert_states_snapshot_semantics(sug) -> None:
    assert sug.stock_basis == "synthetic_distributor_snapshot"
    assert sug.snapshot_date == date(2026, 11, 20)
    assert sug.is_reserved is False and sug.fulfilment_guaranteed is False and sug.is_live_inventory is False
    assert sug.requires_order_time_revalidation is True
    note = sug.stock_note
    for phrase in ("synthetic snapshot of 2026-11-20", "snapshot stock, not live", "not reserved for this retailer",
                   "other retailers' orders can consume it", "revalidated by the future order-management engine",
                   "fulfilment not guaranteed"):
        assert phrase in note, (sug.retailer_id, sug.sku_id, phrase)
    if sug.capped_by_stock:
        assert "(not reserved; other retailers may order them)" in sug.explanation


def test_two_retailers_recommended_against_the_same_snapshot_stock(conn, settings, dump, loaded_db):
    """R061 and R063 share D007's 11-unit P013 snapshot: each is capped alone, nothing is reserved."""
    s = dataclasses.replace(settings, business_date=date(2026, 12, 8))
    before_db = dump(loaded_db)
    before_stock = list_distributor_inventory(conn, "D007")

    first = {rid: recommend_for_retailer(conn, rid, s) for rid in ("R061", "R063")}
    second = {rid: recommend_for_retailer(conn, rid, s) for rid in ("R063", "R061")}  # reverse order

    lines = {rid: next(g for g in r.suggestions if g.sku_id == "P013") for rid, r in first.items()}
    assert {rid: g.distributor_id for rid, g in lines.items()} == {"R061": "D007", "R063": "D007"}
    assert {rid: g.suggested_quantity_units for rid, g in lines.items()} == {"R061": 9, "R063": 11}
    snapshot = {g.available_in_snapshot_units for g in lines.values()}
    assert snapshot == {11}  # both read the same snapshot figure
    # The per-retailer cap holds; the combined suggestion exceeds the snapshot because nothing is allocated.
    assert all(g.suggested_quantity_units <= 11 for g in lines.values())
    assert sum(g.suggested_quantity_units for g in lines.values()) == 20 > 11
    for rid, g in lines.items():
        _assert_states_snapshot_semantics(g)
        assert SHARED_STOCK_NOTE in first[rid].disclaimers

    # No reservation or allocation: results do not depend on who was recommended first,
    # and the snapshot and the database are untouched.
    assert first == second
    assert list_distributor_inventory(conn, "D007") == before_stock
    assert dump(loaded_db) == before_db


@pytest.mark.parametrize("field, forbidden", [("is_reserved", True), ("fulfilment_guaranteed", True),
                                               ("is_live_inventory", True),
                                               ("requires_order_time_revalidation", False), ("stock_basis", "live")])
def test_suggestion_cannot_claim_reservation_or_guarantee(conn, settings, field, forbidden):
    from pydantic import ValidationError

    from app.domain.recommendations import ReplenishmentSuggestion

    s = dataclasses.replace(settings, business_date=date(2026, 12, 8))
    suggestion = recommend_for_retailer(conn, "R061", s).suggestions[0]
    data = suggestion.model_dump(exclude={"stock_note"})
    ReplenishmentSuggestion.model_validate(data)  # the real values are valid
    with pytest.raises(ValidationError) as excinfo:
        ReplenishmentSuggestion.model_validate({**data, field: forbidden})
    assert [e["loc"] for e in excinfo.value.errors()] == [(field,)]


# Documented in docs/business_logic.md.
DOCUMENTED_STATUS_COUNTS = {
    date(2026, 11, 20): {"READY": 21, "NOT_DUE": 76, "BLOCKED_DO_NOT_CALL": 3},
    date(2026, 12, 7): {"READY": 83, "NOT_DUE": 14, "BLOCKED_DO_NOT_CALL": 3},
    date(2026, 12, 8): {"READY": 86, "NOT_DUE": 11, "BLOCKED_DO_NOT_CALL": 3},
}


@pytest.mark.parametrize("business_date", DATES)
def test_documented_status_counts(conn, settings, catalogue, business_date):
    s = dataclasses.replace(settings, business_date=business_date)
    counts: dict[str, int] = {}
    for rid in ALL_RETAILERS:
        status = recommend(load_retailer_context(conn, rid, s), catalogue).status.value
        counts[status] = counts.get(status, 0) + 1
    assert counts == DOCUMENTED_STATUS_COUNTS[business_date]
