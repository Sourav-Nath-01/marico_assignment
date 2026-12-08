"""Part 1: retailer context engine."""

from __future__ import annotations

import dataclasses
from datetime import date, time

import pytest
from pydantic import ValidationError

from app.data import repository
from app.domain.context import DistributorStockSection, RetailerContext
from app.domain.errors import DataIntegrityError, UnknownRetailerError
from app.domain.recommendations import RecommendationStatus, recommend
from app.services.retailer_intelligence import find_retailers_by_name, load_retailer_context

DO_NOT_CALL = ("R001", "R025", "R082")
DATES = (date(2026, 11, 20), date(2026, 12, 7), date(2026, 12, 8))


def test_context_for_existing_retailer_has_all_required_information(context_for):
    ctx = context_for("R039")
    r, p = ctx.retailer, ctx.preferences
    # 1-5: identity, location, language, outlet, mapped distributor
    assert (r.retailer_id, r.retailer_name) == ("R039", "Anand Stores")
    assert (r.city, r.state) == ("Patna", "Bihar")
    assert r.preferred_language == p.preferred_language == "Hindi"
    assert (r.retailer_segment, r.outlet_type) == ("Medium", "Kirana")
    assert ctx.distributor_id == r.distributor_id == "D004"
    # 6-10: preferences, brands, frequency, typical order value, do-not-call
    assert (p.calling_window_start, p.calling_window_end) == (time(12, 0), time(14, 0))
    assert p.preferred_brands == ("Set Wet", "Saffola", "Parachute", "Livon")
    assert ctx.purchase_frequency_days == 11
    assert p.typical_order_value_inr == 8601
    assert ctx.do_not_call is False
    # 11: purchase history for every recorded SKU
    assert len(ctx.purchase_history.records) == 10
    assert {h.retailer_id for h in ctx.purchase_history.records} == {"R039"}
    # 12: inventory at the mapped distributor only, for the whole catalogue
    assert len(ctx.distributor_stock.records) == 20
    assert {i.distributor_id for i in ctx.distributor_stock.records} == {"D004"}
    assert ctx.distributor_stock.for_sku("P017").snapshot_available_units == 9
    assert (ctx.business_date, ctx.snapshot_date, ctx.inventory_age_days) == (date(2026, 11, 20),) * 2 + (0,)


def test_context_separates_historical_from_current_and_snapshot_information(context_for):
    data = context_for("R039").model_dump(mode="json")
    assert set(data) == {"business_date", "retailer", "preferences", "purchase_history",
                         "distributor_stock", "inventory_age_days"}
    assert data["purchase_history"]["basis"] == "historical_purchase_summary"
    assert "not the retailer's current shelf stock" in data["purchase_history"]["note"]
    assert data["distributor_stock"]["basis"] == "distributor_inventory_snapshot"
    assert "not live stock" in data["distributor_stock"]["note"]
    assert data["distributor_stock"]["snapshot_date"] == "2026-11-20"


def test_context_uses_the_configured_business_date(context_for):
    ctx = context_for("R039", date(2026, 12, 8))
    assert ctx.business_date == date(2026, 12, 8)
    assert ctx.snapshot_date == date(2026, 11, 20)
    assert ctx.inventory_age_days == 18


def test_unknown_retailer_is_refused(conn, settings):
    with pytest.raises(UnknownRetailerError, match="R999"):
        load_retailer_context(conn, "R999", settings)


@pytest.mark.parametrize("not_an_id", ["Anand Stores", "anand stores", "r039", " R039", ""])
def test_retailer_is_identified_by_exact_id_only(conn, settings, not_an_id):
    with pytest.raises(UnknownRetailerError):
        load_retailer_context(conn, not_an_id, settings)


def test_duplicate_names_return_candidates_not_an_identity(conn, context_for):
    matches = find_retailers_by_name(conn, "  anand   STORES ")
    assert matches.identified is False
    assert [(c.retailer_id, c.city, c.distributor_id) for c in matches.candidates] == [
        ("R039", "Patna", "D004"), ("R067", "Mumbai", "D007")]
    first, second = context_for("R039"), context_for("R067")
    assert first.retailer.retailer_name == second.retailer.retailer_name
    assert (first.retailer.city, first.distributor_id) != (second.retailer.city, second.distributor_id)
    assert first.purchase_history != second.purchase_history


def test_every_shared_name_lists_all_its_retailers(conn):
    by_name: dict[str, set[str]] = {}
    for r in repository.list_retailers(conn):
        by_name.setdefault(r.retailer_name, set()).add(r.retailer_id)
    shared = {name: ids for name, ids in by_name.items() if len(ids) > 1}
    assert len(shared) == 20  # observed in the dataset
    for name, ids in shared.items():
        assert {c.retailer_id for c in find_retailers_by_name(conn, name).candidates} == ids


@pytest.mark.parametrize("retailer_id", DO_NOT_CALL)
@pytest.mark.parametrize("business_date", DATES)
def test_do_not_call_retailer_is_blocked_before_any_recommendation(context_for, catalogue, retailer_id, business_date):
    ctx = context_for(retailer_id, business_date)
    assert ctx.do_not_call is True
    response = recommend(ctx, catalogue)
    assert response.status is RecommendationStatus.BLOCKED_DO_NOT_CALL
    assert response.agent_ready is False
    assert response.suggestions == () and response.cross_sell is None and response.due is None
    assert response.excluded == () and response.out_of_stock_alternatives == ()
    assert "do-not-call" in response.message


def test_context_refuses_inventory_from_another_distributor(context_for):
    ctx, other = context_for("R039"), context_for("R041")  # D004 vs D005
    with pytest.raises(ValidationError, match="mapped"):
        RetailerContext(business_date=ctx.business_date, retailer=ctx.retailer, preferences=ctx.preferences,
                        purchase_history=ctx.purchase_history, distributor_stock=other.distributor_stock)


def test_stock_section_refuses_mixed_distributors(context_for):
    ctx, other = context_for("R039"), context_for("R041")
    mixed = ctx.distributor_stock.records[:-1] + other.distributor_stock.records[-1:]
    with pytest.raises(ValidationError, match="cannot be part of"):
        DistributorStockSection(distributor_id="D004", snapshot_date=ctx.snapshot_date, records=mixed)


def test_context_refuses_another_retailers_history_or_preferences(context_for):
    ctx, other = context_for("R039"), context_for("R067")
    with pytest.raises(ValidationError, match="belongs to R067"):
        RetailerContext(business_date=ctx.business_date, retailer=ctx.retailer, preferences=ctx.preferences,
                        purchase_history=other.purchase_history, distributor_stock=ctx.distributor_stock)
    with pytest.raises(ValidationError, match="preferences belong to R067"):
        RetailerContext(business_date=ctx.business_date, retailer=ctx.retailer, preferences=other.preferences,
                        purchase_history=ctx.purchase_history, distributor_stock=ctx.distributor_stock)


def test_context_refuses_business_date_before_snapshot(context_for):
    ctx = context_for("R039")
    with pytest.raises(ValidationError, match="earlier than the inventory snapshot"):
        RetailerContext(business_date=date(2026, 11, 19), retailer=ctx.retailer, preferences=ctx.preferences,
                        purchase_history=ctx.purchase_history, distributor_stock=ctx.distributor_stock)


def test_snapshot_date_must_match_settings(conn, settings):
    shifted = dataclasses.replace(settings, snapshot_date=date(2026, 11, 21), business_date=date(2026, 11, 21))
    with pytest.raises(DataIntegrityError, match="snapshot date"):
        load_retailer_context(conn, "R039", shifted)


def test_context_is_immutable(context_for):
    ctx = context_for("R039")
    with pytest.raises(ValidationError):
        ctx.business_date = date(2027, 1, 1)  # type: ignore[misc]
