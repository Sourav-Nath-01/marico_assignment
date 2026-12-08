"""Retailer-level replenishment due-ness (an input to campaign eligibility).

Approved formula (docs/architecture_decisions.md AD-02)::

    LatestOrderAge(r, D) = MIN over r's supplied retailer-SKU purchase-history
                           records of (D - last_order_date), in days
    due(r, D)            <=> LatestOrderAge(r, D) >= Purchase_Frequency_Days(r)

LatestOrderAge is the age of the latest *recorded* SKU purchase in the supplied
history (10 SKU summaries per retailer). It is not necessarily the retailer's
latest overall purchase: other SKUs or channels are not in the data.

This module decides only whether a *retailer* is due. Which SKUs to suggest is
a separate, SKU-level decision (``app.domain.recommendations``). Do-not-call,
calling windows and callbacks are not part of due-ness either; campaign
execution is not implemented in this phase.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, timedelta

from pydantic import Field, computed_field, model_validator

from app.domain.base import FrozenModel
from app.domain.context import RetailerContext
from app.domain.errors import NoPurchaseHistoryError
from app.domain.models import PurchaseHistoryRecord

LATEST_ORDER_AGE_CAVEAT = (
    "LatestOrderAge uses the latest recorded SKU purchase in the supplied purchase history "
    "(one summary per retailer-SKU), not necessarily the retailer's latest overall purchase."
)


def sku_age_days(record: PurchaseHistoryRecord, as_of: date) -> int:
    """Days from the record's last order to ``as_of``; a negative age is a data error."""
    age = record.age_days(as_of)
    if age < 0:
        raise ValueError(
            f"date {as_of} is before the last order date {record.last_order_date} "
            f"of purchase-history record {record.history_record_id}"
        )
    return age


def latest_order_age_days(records: Iterable[PurchaseHistoryRecord], as_of: date) -> int:
    """LatestOrderAge: the minimum SKU age over the supplied records."""
    ages = [sku_age_days(r, as_of) for r in records]
    if not ages:
        raise NoPurchaseHistoryError("LatestOrderAge needs at least one purchase-history record")
    return min(ages)


def is_due(latest_order_age: int, purchase_frequency_days: int) -> bool:
    """``latest_order_age >= purchase_frequency_days`` (inclusive, as approved)."""
    if purchase_frequency_days <= 0:
        raise ValueError("purchase_frequency_days must be positive")
    if latest_order_age < 0:
        raise ValueError("latest_order_age cannot be negative")
    return latest_order_age >= purchase_frequency_days


class DueAssessment(FrozenModel):
    """Whether one retailer is due for a replenishment call on ``business_date``."""

    retailer_id: str = Field(min_length=1)
    business_date: date
    latest_recorded_order_date: date
    latest_order_age_days: int = Field(ge=0)
    purchase_frequency_days: int = Field(gt=0)
    is_due: bool
    due_date: date  # latest_recorded_order_date + purchase_frequency_days
    days_until_due: int = Field(ge=0)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def caveat(self) -> str:
        return LATEST_ORDER_AGE_CAVEAT

    @model_validator(mode="after")
    def _consistent(self) -> DueAssessment:
        if (self.business_date - self.latest_recorded_order_date).days != self.latest_order_age_days:
            raise ValueError("latest_order_age_days does not match the dates")
        if self.is_due != (self.latest_order_age_days >= self.purchase_frequency_days):
            raise ValueError("is_due contradicts the formula")
        if self.due_date != self.latest_recorded_order_date + timedelta(days=self.purchase_frequency_days):
            raise ValueError("due_date does not match the formula")
        if self.days_until_due != max(0, (self.due_date - self.business_date).days):
            raise ValueError("days_until_due does not match due_date")
        return self


def assess_due(
    retailer_id: str,
    records: Iterable[PurchaseHistoryRecord],
    purchase_frequency_days: int,
    as_of: date,
) -> DueAssessment:
    """Pure due assessment from a retailer's purchase-history records."""
    records = tuple(records)
    for record in records:
        if record.retailer_id != retailer_id:
            raise ValueError(f"record {record.history_record_id} belongs to {record.retailer_id}, not {retailer_id}")
    age = latest_order_age_days(records, as_of)
    latest = max(r.last_order_date for r in records)
    due_date = latest + timedelta(days=purchase_frequency_days)
    return DueAssessment(
        retailer_id=retailer_id,
        business_date=as_of,
        latest_recorded_order_date=latest,
        latest_order_age_days=age,
        purchase_frequency_days=purchase_frequency_days,
        is_due=is_due(age, purchase_frequency_days),
        due_date=due_date,
        days_until_due=max(0, (due_date - as_of).days),
    )


def assess_context_due(context: RetailerContext) -> DueAssessment:
    """Due assessment on the context's business date."""
    return assess_due(
        context.retailer_id,
        context.purchase_history.records,
        context.purchase_frequency_days,
        context.business_date,
    )
