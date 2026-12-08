"""Part 2: retailer-level replenishment due logic."""

from __future__ import annotations

import dataclasses
from datetime import date

import pytest

from app.config import DEFAULT_SNAPSHOT_DATE, get_settings
from app.data.repository import latest_order_ages
from app.domain.errors import NoPurchaseHistoryError
from app.domain.replenishment_due import (
    LATEST_ORDER_AGE_CAVEAT,
    assess_context_due,
    assess_due,
    is_due,
    latest_order_age_days,
)
from app.services.retailer_intelligence import assess_all_due, due_retailer_ids

EXPECTED_DUE = [(date(2026, 11, 20), 21), (date(2026, 12, 7), 85), (date(2026, 12, 8), 88)]


@pytest.mark.parametrize("business_date, expected", EXPECTED_DUE)
def test_due_counts_match_the_approved_figures(conn, settings, business_date, expected):
    assert len(due_retailer_ids(conn, dataclasses.replace(settings, business_date=business_date))) == expected


@pytest.mark.parametrize("business_date, _", EXPECTED_DUE)
def test_pure_functions_agree_with_the_phase1_sql_accessor(conn, settings, business_date, _):
    assessments = assess_all_due(conn, dataclasses.replace(settings, business_date=business_date))
    assert len(assessments) == 100  # due-ness is assessed before do-not-call and other restrictions
    assert {a.retailer_id: a.latest_order_age_days for a in assessments} == latest_order_ages(conn, business_date)


def test_due_comparison_is_inclusive(context_for):
    assessment = assess_context_due(context_for("R039"))  # min SKU age 11, frequency 11
    assert (assessment.latest_order_age_days, assessment.purchase_frequency_days) == (11, 11)
    assert assessment.is_due and assessment.days_until_due == 0
    assert is_due(11, 11) and not is_due(10, 11)


def test_not_due_retailer_reports_when_it_becomes_due(context_for):
    assessment = assess_context_due(context_for("R002"))
    assert not assessment.is_due
    assert (assessment.latest_order_age_days, assessment.purchase_frequency_days) == (16, 27)
    assert assessment.due_date == date(2026, 12, 1) and assessment.days_until_due == 11
    later = assess_context_due(context_for("R002", date(2026, 12, 1)))
    assert later.is_due and later.days_until_due == 0


def test_latest_order_age_is_the_minimum_over_supplied_sku_records(context_for):
    ctx = context_for("R039")
    records = ctx.purchase_history.records
    assert latest_order_age_days(records, ctx.business_date) == min(r.age_days(ctx.business_date) for r in records)
    assert latest_order_age_days(records[:1], ctx.business_date) == records[0].age_days(ctx.business_date)


def test_caveat_states_latest_recorded_purchase(context_for):
    assessment = assess_context_due(context_for("R039"))
    assert assessment.caveat == LATEST_ORDER_AGE_CAVEAT
    assert "latest recorded SKU purchase" in assessment.caveat
    assert "not necessarily the retailer's latest overall purchase" in assessment.caveat


def test_due_is_retailer_level_and_ignores_do_not_call(conn, settings):
    later = dataclasses.replace(settings, business_date=date(2026, 12, 8))
    due = due_retailer_ids(conn, later)
    assert {"R001", "R025", "R082"} & set(due)  # counted here; blocked later by the recommendation gate


def test_invalid_inputs_are_rejected(context_for):
    ctx = context_for("R039")
    with pytest.raises(NoPurchaseHistoryError):
        latest_order_age_days([], ctx.business_date)
    with pytest.raises(ValueError, match="before the last order date"):
        latest_order_age_days(ctx.purchase_history.records, date(2026, 11, 1))
    with pytest.raises(ValueError, match="positive"):
        is_due(5, 0)
    with pytest.raises(ValueError, match="belongs to R039"):
        assess_due("R040", ctx.purchase_history.records, 11, ctx.business_date)


def test_default_dates_are_unchanged(monkeypatch):
    monkeypatch.delenv("MARICO_BUSINESS_DATE", raising=False)
    monkeypatch.delenv("MARICO_SNAPSHOT_DATE", raising=False)
    settings = get_settings()
    assert settings.snapshot_date == settings.business_date == DEFAULT_SNAPSHOT_DATE == date(2026, 11, 20)
