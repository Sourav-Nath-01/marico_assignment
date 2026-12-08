"""Everything known about one retailer, separated by what kind of information it is.

A ``RetailerContext`` has four parts, and the distinction matters for what the
agent may say:

* ``retailer`` and ``preferences`` - current reference data (identity, location,
  segment, mapped distributor, calling window, preferred brands, purchase
  frequency, typical order value, do-not-call flag, unverified cross-sell hint);
* ``purchase_history`` - HISTORICAL per-SKU purchase summaries. They describe
  past orders only; they say nothing about the retailer's current shelf stock;
* ``distributor_stock`` - a point-in-time SNAPSHOT of the mapped distributor's
  inventory, never live stock;
* ``business_date`` - the simulated "today" from ``Settings``.

The retailer is identified by ``Retailer_ID`` only. The model refuses to hold
inventory from any distributor other than the retailer's mapped distributor,
so every stock check built on a context uses the right distributor.
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import Field, computed_field, model_validator

from app.domain.base import FrozenModel
from app.domain.models import InventoryRecord, PurchaseHistoryRecord, Retailer, RetailerPreferences

HISTORY_NOTE = (
    "Historical purchase summaries: one record per retailer-SKU with the last order date, "
    "last and previous order quantities and average monthly quantity. They describe past "
    "purchases only and are not the retailer's current shelf stock."
)
STOCK_NOTE = (
    "Synthetic point-in-time inventory snapshot of the retailer's mapped distributor. "
    "It is not live stock and may have changed since the snapshot date."
)


class PurchaseHistorySection(FrozenModel):
    """Historical purchase summaries (one per SKU) for one retailer."""

    basis: Literal["historical_purchase_summary"] = "historical_purchase_summary"
    records: tuple[PurchaseHistoryRecord, ...] = Field(min_length=1)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def note(self) -> str:
        return HISTORY_NOTE

    @model_validator(mode="after")
    def _one_record_per_sku(self) -> PurchaseHistorySection:
        skus = [r.sku_id for r in self.records]
        if len(set(skus)) != len(skus):
            raise ValueError("purchase history must have at most one record per SKU")
        return self

    @property
    def sku_ids(self) -> tuple[str, ...]:
        return tuple(r.sku_id for r in self.records)

    def for_sku(self, sku_id: str) -> PurchaseHistoryRecord | None:
        return next((r for r in self.records if r.sku_id == sku_id), None)


class DistributorStockSection(FrozenModel):
    """Inventory snapshot of exactly one distributor, all rows from one snapshot date."""

    basis: Literal["distributor_inventory_snapshot"] = "distributor_inventory_snapshot"
    distributor_id: str = Field(min_length=1)
    snapshot_date: date
    records: tuple[InventoryRecord, ...] = Field(min_length=1)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def note(self) -> str:
        return STOCK_NOTE

    @model_validator(mode="after")
    def _single_distributor_and_date(self) -> DistributorStockSection:
        for record in self.records:
            if record.distributor_id != self.distributor_id:
                raise ValueError(
                    f"inventory record for {record.distributor_id} cannot be part of "
                    f"distributor {self.distributor_id}'s stock snapshot"
                )
            if record.snapshot_date != self.snapshot_date:
                raise ValueError("all inventory records in one snapshot must share its snapshot_date")
        skus = [r.sku_id for r in self.records]
        if len(set(skus)) != len(skus):
            raise ValueError("a stock snapshot must have at most one record per SKU")
        return self

    def for_sku(self, sku_id: str) -> InventoryRecord | None:
        return next((r for r in self.records if r.sku_id == sku_id), None)


class RetailerContext(FrozenModel):
    """Complete, internally consistent context for one retailer on one business date."""

    business_date: date
    retailer: Retailer
    preferences: RetailerPreferences
    purchase_history: PurchaseHistorySection
    distributor_stock: DistributorStockSection

    @model_validator(mode="after")
    def _consistent(self) -> RetailerContext:
        rid = self.retailer.retailer_id
        if self.preferences.retailer_id != rid:
            raise ValueError(f"preferences belong to {self.preferences.retailer_id}, not {rid}")
        for record in self.purchase_history.records:
            if record.retailer_id != rid:
                raise ValueError(f"purchase-history record {record.history_record_id} belongs to {record.retailer_id}")
        if self.distributor_stock.distributor_id != self.retailer.distributor_id:
            raise ValueError(
                f"stock snapshot is for {self.distributor_stock.distributor_id}, but {rid} is mapped to "
                f"{self.retailer.distributor_id}; stock is only ever checked at the mapped distributor"
            )
        if self.business_date < self.distributor_stock.snapshot_date:
            raise ValueError("business date cannot be earlier than the inventory snapshot date")
        latest = max(r.last_order_date for r in self.purchase_history.records)
        if self.business_date < latest:
            raise ValueError(f"business date {self.business_date} is before a recorded order on {latest}")
        return self

    @property
    def retailer_id(self) -> str:
        return self.retailer.retailer_id

    @property
    def distributor_id(self) -> str:
        """The mapped distributor - the only distributor used for this retailer's stock."""
        return self.retailer.distributor_id

    @property
    def do_not_call(self) -> bool:
        return self.preferences.do_not_call

    @property
    def purchase_frequency_days(self) -> int:
        return self.preferences.purchase_frequency_days

    @property
    def snapshot_date(self) -> date:
        return self.distributor_stock.snapshot_date

    @computed_field  # type: ignore[prop-decorator]
    @property
    def inventory_age_days(self) -> int:
        """Days between the inventory snapshot and the business date."""
        return (self.business_date - self.distributor_stock.snapshot_date).days
