"""Personalised replenishment suggestions for one retailer.

Gates (retailer level), in order:

1. do-not-call -> ``BLOCKED_DO_NOT_CALL``: nothing agent-ready is produced;
2. not due (``app.domain.replenishment_due``) -> ``NOT_DUE``: due information only,
   no replenishment pitch;
3. otherwise the retailer's usual SKUs are ranked (SKU level).

Per retailer-SKU purchase-history record, on business date D::

    SKU age      = D - last_order_date                              (days)
    pressure     = SKU age / Purchase_Frequency_Days                (exact fraction)
    cycle qty    = ceil(Average_Monthly_Quantity_Units x Purchase_Frequency_Days / 30)
    suggested    = min(max(cycle qty, MOQ), snapshot units at the mapped distributor)

A SKU is excluded when its average monthly quantity is 0, its snapshot stock is
0, or its snapshot stock is below its MOQ. The rest are ranked by pressure
(highest first), then average monthly quantity (highest first), then SKU ID, a
total order that does not depend on input order. At most three are returned.

The suggested quantity estimates one normal replenishment cycle from past
purchase rates. Purchase history is not a measure of the retailer's current
shelf stock, and nothing here claims it is.

Stock semantics. The stock cap is per retailer against the synthetic
distributor snapshot. It is not live stock and nothing is reserved or
allocated: two retailers of the same distributor can each be offered up to the
whole snapshot quantity of a SKU, and one retailer's order can consume stock
another was offered. Every suggestion inherits ``SnapshotStockSemantics``
(``is_live_inventory=False``, ``is_reserved=False``,
``fulfilment_guaranteed=False``, ``requires_order_time_revalidation=True``,
``snapshot_date``) and states it in ``stock_note``; the response carries
``inventory_age_days``. The future order-management engine must revalidate
stock before accepting any order. Nothing is reserved, ordered or confirmed here.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from fractions import Fraction
from pydantic import Field, computed_field, model_validator

from app.domain.alternatives import PackAlternatives, find_pack_alternatives
from app.domain.base import FrozenModel
from app.domain.catalogue import Catalogue
from app.domain.context import RetailerContext
from app.domain.cross_sell import CrossSellAssessment, evaluate_cross_sell
from app.domain.errors import InventoryRecordMissingError
from app.domain.inventory import SHARED_STOCK_NOTE, SnapshotStockSemantics, shared_stock_note, snapshot_disclosure
from app.domain.models import Product, PurchaseHistoryRecord, StockStatus
from app.domain.pricing import PRICING_NOTE, estimate_line
from app.domain.replenishment_due import DueAssessment, assess_context_due, sku_age_days

MAX_PRIMARY_SUGGESTIONS = 3
DAYS_PER_MONTH = 30

HISTORY_DISCLAIMER = (
    "Suggested quantities estimate one normal replenishment cycle from past purchase rates. "
    "Purchase history does not show the retailer's current shelf stock; do not claim it does."
)


class RecommendationStatus(StrEnum):
    READY = "READY"
    NOT_DUE = "NOT_DUE"
    BLOCKED_DO_NOT_CALL = "BLOCKED_DO_NOT_CALL"
    NO_ELIGIBLE_SKUS = "NO_ELIGIBLE_SKUS"


class ExclusionReason(StrEnum):
    ZERO_DEMAND = "ZERO_DEMAND"
    OUT_OF_STOCK = "OUT_OF_STOCK"
    INSUFFICIENT_STOCK_FOR_MOQ = "INSUFFICIENT_STOCK_FOR_MOQ"


STOCK_EXCLUSIONS = frozenset({ExclusionReason.OUT_OF_STOCK, ExclusionReason.INSUFFICIENT_STOCK_FOR_MOQ})


# --------------------------------------------------------------------------
# Pure formulas
# --------------------------------------------------------------------------


def replenishment_pressure(sku_age: int, purchase_frequency_days: int) -> Fraction:
    """SKU age / purchase frequency, as an exact fraction (no float ties or drift)."""
    if purchase_frequency_days <= 0:
        raise ValueError("purchase_frequency_days must be positive")
    if sku_age < 0:
        raise ValueError("SKU age cannot be negative")
    return Fraction(sku_age, purchase_frequency_days)


def cycle_quantity(average_monthly_units: int, purchase_frequency_days: int) -> int:
    """ceil(average monthly units x frequency / 30), in exact integer arithmetic."""
    if average_monthly_units < 0:
        raise ValueError("average monthly units cannot be negative")
    if purchase_frequency_days <= 0:
        raise ValueError("purchase_frequency_days must be positive")
    return -(-(average_monthly_units * purchase_frequency_days) // DAYS_PER_MONTH)


def suggested_quantity(cycle_units: int, moq_units: int, available_in_snapshot_units: int) -> int | None:
    """Raise to MOQ, cap at snapshot stock; ``None`` when stock cannot cover the MOQ."""
    if moq_units < 1 or available_in_snapshot_units < 0 or cycle_units < 0:
        raise ValueError("invalid quantity inputs")
    if available_in_snapshot_units < moq_units:
        return None
    return min(max(cycle_units, moq_units), available_in_snapshot_units)


# --------------------------------------------------------------------------
# Result models
# --------------------------------------------------------------------------


class ReplenishmentSuggestion(SnapshotStockSemantics):
    rank: int = Field(ge=1)
    retailer_id: str
    distributor_id: str
    sku_id: str
    display_name: str
    last_order_date: date
    last_order_quantity_units: int = Field(gt=0)        # historical
    average_monthly_quantity_units: int = Field(gt=0)   # historical
    days_since_last_order: int = Field(ge=0)            # on the business date
    purchase_frequency_days: int = Field(gt=0)
    replenishment_pressure: float = Field(ge=0)         # rounded for display; ranking uses the exact value
    cycle_quantity_units: int = Field(ge=0)             # before MOQ and stock cap
    moq_units: int = Field(ge=1)
    suggested_quantity_units: int = Field(gt=0)
    capped_by_stock: bool
    raised_to_moq: bool
    available_in_snapshot_units: int = Field(gt=0)
    snapshot_stock_status: StockStatus
    unit_billing_price_inr: int = Field(gt=0)
    estimated_line_value_inr: int = Field(gt=0)
    explanation: str

    @computed_field  # type: ignore[prop-decorator]
    @property
    def stock_note(self) -> str:
        """Snapshot not live, its date, not reserved, shared with other retailers, revalidate, no guarantee."""
        return shared_stock_note(self.available_in_snapshot_units, self.distributor_id, self.snapshot_date)

    @model_validator(mode="after")
    def _invariants(self) -> ReplenishmentSuggestion:
        if self.suggested_quantity_units > self.available_in_snapshot_units:
            raise ValueError("a suggestion can never exceed snapshot stock")
        if self.suggested_quantity_units < self.moq_units:
            raise ValueError("a suggestion can never be below MOQ")
        if self.estimated_line_value_inr != self.unit_billing_price_inr * self.suggested_quantity_units:
            raise ValueError("line value must be billing price x suggested quantity")
        return self


class ExcludedSku(FrozenModel):
    sku_id: str
    display_name: str
    reason: ExclusionReason
    replenishment_pressure: float = Field(ge=0)
    available_in_snapshot_units: int = Field(ge=0)
    detail: str


class RecommendationResponse(FrozenModel):
    status: RecommendationStatus
    retailer_id: str
    distributor_id: str
    business_date: date
    snapshot_date: date
    inventory_age_days: int = Field(ge=0)
    message: str
    due: DueAssessment | None = None
    suggestions: tuple[ReplenishmentSuggestion, ...] = ()
    further_eligible_sku_ids: tuple[str, ...] = ()  # ranked 4th onwards, in order
    excluded: tuple[ExcludedSku, ...] = ()
    out_of_stock_alternatives: tuple[PackAlternatives, ...] = ()
    cross_sell: CrossSellAssessment | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def agent_ready(self) -> bool:
        return self.status is RecommendationStatus.READY

    @computed_field  # type: ignore[prop-decorator]
    @property
    def estimated_total_inr(self) -> int:
        """Illustrative sum of the suggestion lines (billing price; nothing added or deducted)."""
        return sum(s.estimated_line_value_inr for s in self.suggestions)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def disclaimers(self) -> tuple[str, ...]:
        if self.status is RecommendationStatus.BLOCKED_DO_NOT_CALL:
            return ()
        return (
            HISTORY_DISCLAIMER,
            snapshot_disclosure(self.distributor_id, self.snapshot_date, self.business_date),
            SHARED_STOCK_NOTE,
            PRICING_NOTE,
        )

    @model_validator(mode="after")
    def _gates(self) -> RecommendationResponse:
        if len(self.suggestions) > MAX_PRIMARY_SUGGESTIONS:
            raise ValueError(f"at most {MAX_PRIMARY_SUGGESTIONS} primary suggestions")
        if (self.status is RecommendationStatus.READY) != bool(self.suggestions):
            raise ValueError("suggestions exist exactly when the status is READY")
        if self.status in (RecommendationStatus.BLOCKED_DO_NOT_CALL, RecommendationStatus.NOT_DUE):
            if self.excluded or self.out_of_stock_alternatives or self.cross_sell or self.further_eligible_sku_ids:
                raise ValueError(f"a {self.status} response carries no pitch content")
        if self.status is RecommendationStatus.BLOCKED_DO_NOT_CALL and self.due is not None:
            raise ValueError("a do-not-call response carries no assessment")
        if [s.rank for s in self.suggestions] != list(range(1, len(self.suggestions) + 1)):
            raise ValueError("suggestions must be ranked 1..n")
        return self


# --------------------------------------------------------------------------
# Ranking
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Candidate:
    """Internal: one usual SKU with its computed age, pressure and stock."""

    record: PurchaseHistoryRecord
    product: Product
    age: int
    pressure: Fraction
    available_in_snapshot: int
    stock_status: StockStatus

    def sort_key(self) -> tuple[Fraction, int, str]:
        return (-self.pressure, -self.record.average_monthly_quantity_units, self.record.sku_id)


def _explain(c: _Candidate, freq: int, cycle: int, suggested: int, business_date: date, distributor_id: str,
             snapshot_date: date) -> str:
    avg = c.record.average_monthly_quantity_units
    parts = [
        f"{c.product.display_name} was last ordered on {c.record.last_order_date.isoformat()}, "
        f"{c.age} days before {business_date.isoformat()}; the purchase cycle is {freq} days "
        f"(pressure {float(c.pressure):.2f}).",
        f"Average monthly quantity {avg} units, so one cycle is ceil({avg} x {freq} / 30) = {cycle} units.",
    ]
    if suggested > cycle:
        parts.append(f"Raised to the MOQ of {c.product.moq_units}.")
    if suggested < max(cycle, c.product.moq_units):
        parts.append(f"Capped at the {c.available_in_snapshot} units in {distributor_id}'s "
                     f"{snapshot_date.isoformat()} snapshot (not reserved; other retailers may order them).")
    parts.append("This estimates one normal replenishment cycle; it is not a statement about the "
                 "retailer's current shelf stock.")
    return " ".join(parts)


def rank_replenishment(
    context: RetailerContext, catalogue: Catalogue
) -> tuple[tuple[ReplenishmentSuggestion, ...], tuple[ExcludedSku, ...]]:
    """Every eligible usual SKU, ranked, and every excluded one with its reason (both in rank order)."""
    freq = context.purchase_frequency_days
    candidates: list[_Candidate] = []
    for record in context.purchase_history.records:
        product = catalogue.require(record.sku_id)
        stock = context.distributor_stock.for_sku(record.sku_id)
        if stock is None:
            raise InventoryRecordMissingError(
                f"distributor {context.distributor_id} has no inventory record for {record.sku_id}")
        age = sku_age_days(record, context.business_date)
        candidates.append(_Candidate(record=record, product=product, age=age,
                                     pressure=replenishment_pressure(age, freq),
                                     available_in_snapshot=stock.snapshot_available_units,
                                     stock_status=stock.stock_status))
    candidates.sort(key=_Candidate.sort_key)

    suggestions: list[ReplenishmentSuggestion] = []
    excluded: list[ExcludedSku] = []
    for c in candidates:
        avg, moq = c.record.average_monthly_quantity_units, c.product.moq_units
        reason: ExclusionReason | None = None
        if avg == 0:
            reason, detail = ExclusionReason.ZERO_DEMAND, "average monthly quantity is 0; no demand to replenish"
        elif c.available_in_snapshot == 0:
            reason, detail = ExclusionReason.OUT_OF_STOCK, (
                f"0 units at {context.distributor_id} in the {context.snapshot_date.isoformat()} snapshot")
        elif c.available_in_snapshot < moq:
            reason, detail = ExclusionReason.INSUFFICIENT_STOCK_FOR_MOQ, (
                f"{c.available_in_snapshot} units in the snapshot, below the MOQ of {moq}")
        if reason is not None:
            excluded.append(ExcludedSku(sku_id=c.record.sku_id, display_name=c.product.display_name, reason=reason,
                                        replenishment_pressure=round(float(c.pressure), 4),
                                        available_in_snapshot_units=c.available_in_snapshot, detail=detail))
            continue
        cycle = cycle_quantity(avg, freq)
        quantity = suggested_quantity(cycle, moq, c.available_in_snapshot)
        assert quantity is not None  # stock >= MOQ was checked above
        line = estimate_line(c.product, quantity)
        suggestions.append(ReplenishmentSuggestion(
            rank=len(suggestions) + 1,
            retailer_id=context.retailer_id,
            distributor_id=context.distributor_id,
            sku_id=c.record.sku_id,
            display_name=c.product.display_name,
            last_order_date=c.record.last_order_date,
            last_order_quantity_units=c.record.last_order_quantity_units,
            average_monthly_quantity_units=avg,
            days_since_last_order=c.age,
            purchase_frequency_days=freq,
            replenishment_pressure=round(float(c.pressure), 4),
            cycle_quantity_units=cycle,
            moq_units=moq,
            suggested_quantity_units=quantity,
            capped_by_stock=quantity < max(cycle, moq),
            raised_to_moq=quantity > cycle,
            available_in_snapshot_units=c.available_in_snapshot,
            snapshot_stock_status=c.stock_status,
            unit_billing_price_inr=line.unit_billing_price_inr,
            estimated_line_value_inr=line.line_value_inr,
            snapshot_date=context.snapshot_date,
            explanation=_explain(c, freq, cycle, quantity, context.business_date, context.distributor_id,
                                 context.snapshot_date),
        ))
    return tuple(suggestions), tuple(excluded)


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def recommend(context: RetailerContext, catalogue: Catalogue) -> RecommendationResponse:
    """Agent-ready replenishment suggestions for one retailer, or the reason there are none."""
    base = {
        "retailer_id": context.retailer_id,
        "distributor_id": context.distributor_id,
        "business_date": context.business_date,
        "snapshot_date": context.snapshot_date,
        "inventory_age_days": context.inventory_age_days,
    }
    if context.do_not_call:
        return RecommendationResponse(
            **base, status=RecommendationStatus.BLOCKED_DO_NOT_CALL,
            message="Retailer is marked do-not-call: no recommendation is generated and the retailer must not be called.",
        )

    due = assess_context_due(context)
    if not due.is_due:
        return RecommendationResponse(
            **base, status=RecommendationStatus.NOT_DUE, due=due,
            message=(f"Not due: the latest recorded SKU purchase was {due.latest_order_age_days} days ago and the "
                     f"purchase cycle is {due.purchase_frequency_days} days; due on {due.due_date.isoformat()} "
                     f"({due.days_until_due} days). No replenishment pitch is generated."),
        )

    ranked, excluded = rank_replenishment(context, catalogue)
    purchased = context.purchase_history.sku_ids
    alternatives = tuple(
        find_pack_alternatives(catalogue.require(e.sku_id), catalogue, context.distributor_stock, purchased)
        for e in excluded if e.reason in STOCK_EXCLUSIONS
    )
    cross_sell = evaluate_cross_sell(context, catalogue)
    primary = ranked[:MAX_PRIMARY_SUGGESTIONS]
    if primary:
        status = RecommendationStatus.READY
        total = sum(s.estimated_line_value_inr for s in primary)
        message = f"Due: {len(primary)} replenishment suggestion(s), illustrative value INR {total}."
    else:
        status = RecommendationStatus.NO_ELIGIBLE_SKUS
        message = "Due, but no usual SKU has demand and enough snapshot stock at the mapped distributor."
    return RecommendationResponse(
        **base, status=status, message=message, due=due,
        suggestions=primary,
        further_eligible_sku_ids=tuple(s.sku_id for s in ranked[MAX_PRIMARY_SUGGESTIONS:]),
        excluded=excluded,
        out_of_stock_alternatives=alternatives,
        cross_sell=cross_sell,
    )
