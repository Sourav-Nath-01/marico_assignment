"""Stock checks against the retailer's mapped distributor's inventory snapshot.

* The distributor always comes from the retailer's master data (via
  ``RetailerContext``); there is no parameter through which a caller could
  supply a different distributor.
* Outcomes are ``AVAILABLE_IN_SNAPSHOT`` (request <= snapshot units),
  ``PARTIAL`` (0 < snapshot units < request) and ``OUT_OF_STOCK`` (0 units).
* A request above the snapshot is not accepted. The snapshot quantity is
  returned as information only; the requested quantity is never replaced -
  the retailer decides whether to take less.
* Every stock figure is a snapshot figure, never a promise. Each result
  inherits ``SnapshotStockSemantics``: ``is_live_inventory=False``,
  ``is_reserved=False``, ``fulfilment_guaranteed=False`` and
  ``requires_order_time_revalidation=True`` are fixed by type, so a result
  claiming otherwise cannot be constructed. ``StockCheck`` also carries the
  snapshot date, its age on the business date and a disclosure sentence.
* ``AVAILABLE_IN_SNAPSHOT`` / ``can_fulfil_against_snapshot`` mean only that
  the snapshot figure covers the request. Other retailers' orders can consume
  the same units; the future order-management engine must revalidate stock.
* Nothing is reserved or deducted in this phase.
"""

from __future__ import annotations

from datetime import date
from enum import StrEnum
from typing import Literal

from pydantic import Field, computed_field, model_validator

from app.domain.base import FrozenModel
from app.domain.context import RetailerContext
from app.domain.errors import InventoryRecordMissingError
from app.domain.models import StockStatus
from app.domain.quantity import require_sellable_units

STOCK_BASIS = "synthetic_distributor_snapshot"


class StockOutcome(StrEnum):
    AVAILABLE_IN_SNAPSHOT = "AVAILABLE_IN_SNAPSHOT"
    PARTIAL = "PARTIAL"
    OUT_OF_STOCK = "OUT_OF_STOCK"


def classify_stock(requested_units: int, available_in_snapshot_units: int) -> StockOutcome:
    """Pure outcome rule: the snapshot covers the request, covers part of it, or has no units."""
    require_sellable_units(requested_units, name="requested_units")
    if available_in_snapshot_units < 0:
        raise ValueError("snapshot units cannot be negative")
    if available_in_snapshot_units == 0:
        return StockOutcome.OUT_OF_STOCK
    if requested_units <= available_in_snapshot_units:
        return StockOutcome.AVAILABLE_IN_SNAPSHOT
    return StockOutcome.PARTIAL


def snapshot_disclosure(distributor_id: str, snapshot_date: date, business_date: date) -> str:
    """Wording that must accompany any stock figure shown to an agent or retailer."""
    age = (business_date - snapshot_date).days
    days = "day" if age == 1 else "days"
    return (
        f"Stock at distributor {distributor_id} as recorded in the synthetic inventory snapshot of "
        f"{snapshot_date.isoformat()} ({age} {days} before the business date {business_date.isoformat()}). "
        f"This is not live stock and may have changed."
    )


SHARED_STOCK_NOTE = (
    "Snapshot stock is shared, not reserved: no quantity is held for this retailer, orders from other "
    "retailers served by the same distributor can consume it, and the future order-management engine must "
    "revalidate stock before any order is accepted. Fulfilment is not guaranteed."
)


def shared_stock_note(available_in_snapshot_units: int, distributor_id: str, snapshot_date: date) -> str:
    """Per-line statement of what a snapshot stock figure does and does not promise."""
    return (
        f"{available_in_snapshot_units} units at {distributor_id} in the synthetic snapshot of "
        f"{snapshot_date.isoformat()}: "
        f"snapshot stock, not live; not reserved for this retailer; other retailers' orders can consume it; "
        f"to be revalidated by the future order-management engine before any order; fulfilment not guaranteed."
    )


class SnapshotStockSemantics(FrozenModel):
    """What every stock figure in this phase is, and is not. Shared by all inventory results.

    The flags are ``Literal`` types: a result that claims live, reserved or
    guaranteed stock fails validation.
    """

    stock_basis: Literal["synthetic_distributor_snapshot"] = STOCK_BASIS
    snapshot_date: date
    is_live_inventory: Literal[False] = False
    is_reserved: Literal[False] = False                    # no reservation or allocation exists in this phase
    fulfilment_guaranteed: Literal[False] = False
    requires_order_time_revalidation: Literal[True] = True  # by the future order-management engine


class StockCheck(SnapshotStockSemantics):
    """Result of checking one requested quantity against the mapped distributor's snapshot."""

    retailer_id: str
    distributor_id: str
    sku_id: str
    requested_units: int = Field(gt=0)
    available_in_snapshot_units: int = Field(ge=0)
    snapshot_stock_status: StockStatus  # the dataset's recorded band for the snapshot figure
    outcome: StockOutcome
    business_date: date
    inventory_age_days: int = Field(ge=0)
    disclosure: str

    @computed_field  # type: ignore[prop-decorator]
    @property
    def can_fulfil_against_snapshot(self) -> bool:
        """The snapshot figure covers the request. Not a reservation and not a guarantee of fulfilment."""
        return self.outcome is StockOutcome.AVAILABLE_IN_SNAPSHOT

    @computed_field  # type: ignore[prop-decorator]
    @property
    def shortfall_units(self) -> int:
        return max(0, self.requested_units - self.available_in_snapshot_units)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def requires_retailer_decision(self) -> bool:
        """PARTIAL / OUT_OF_STOCK: the retailer must choose a lower quantity, an alternative or nothing."""
        return self.outcome is not StockOutcome.AVAILABLE_IN_SNAPSHOT

    @computed_field  # type: ignore[prop-decorator]
    @property
    def message(self) -> str:
        if self.outcome is StockOutcome.AVAILABLE_IN_SNAPSHOT:
            return (f"{self.requested_units} units of {self.sku_id} are within the snapshot quantity "
                    f"({self.available_in_snapshot_units}). This is not a reservation and does not guarantee "
                    f"fulfilment; stock must be revalidated before any order.")
        if self.outcome is StockOutcome.OUT_OF_STOCK:
            return f"{self.sku_id} had no units in the snapshot; the request cannot be supplied."
        return (f"Only {self.available_in_snapshot_units} units of {self.sku_id} were in the snapshot, "
                f"{self.shortfall_units} short of the {self.requested_units} requested. The request is not "
                f"changed; ask the retailer whether to take {self.available_in_snapshot_units} instead.")

    @model_validator(mode="after")
    def _consistent(self) -> StockCheck:
        if self.outcome is not classify_stock(self.requested_units, self.available_in_snapshot_units):
            raise ValueError("outcome contradicts the requested and snapshot units")
        if self.inventory_age_days != (self.business_date - self.snapshot_date).days:
            raise ValueError("inventory_age_days does not match the dates")
        return self


def check_stock(context: RetailerContext, sku_id: str, requested_units: int) -> StockCheck:
    """Check ``requested_units`` of ``sku_id`` at the retailer's mapped distributor (snapshot only)."""
    require_sellable_units(requested_units, name="requested_units")
    record = context.distributor_stock.for_sku(sku_id)
    if record is None:
        raise InventoryRecordMissingError(
            f"distributor {context.distributor_id} has no inventory record for {sku_id!r}"
        )
    return StockCheck(
        retailer_id=context.retailer_id,
        distributor_id=context.distributor_id,
        sku_id=sku_id,
        requested_units=requested_units,
        available_in_snapshot_units=record.snapshot_available_units,
        snapshot_stock_status=record.stock_status,
        outcome=classify_stock(requested_units, record.snapshot_available_units),
        snapshot_date=record.snapshot_date,
        business_date=context.business_date,
        inventory_age_days=context.inventory_age_days,
        disclosure=snapshot_disclosure(context.distributor_id, record.snapshot_date, context.business_date),
    )
