"""Build modified retailer contexts and catalogues for tests.

Every helper rebuilds the models through full validation (never
``model_copy(update=...)``, which skips validators), so a test can only
construct contexts the production code could also receive.
"""

from __future__ import annotations

from datetime import date

from app.domain.catalogue import Catalogue
from app.domain.context import DistributorStockSection, PurchaseHistorySection, RetailerContext
from app.domain.models import InventoryRecord, Product, PurchaseHistoryRecord, RetailerPreferences, stock_status_for_units


def rebuild(
    context: RetailerContext,
    *,
    history: tuple[PurchaseHistoryRecord, ...] | None = None,
    stock: tuple[InventoryRecord, ...] | None = None,
    preferences: RetailerPreferences | None = None,
    business_date: date | None = None,
) -> RetailerContext:
    return RetailerContext(
        business_date=business_date or context.business_date,
        retailer=context.retailer,
        preferences=preferences or context.preferences,
        purchase_history=PurchaseHistorySection(records=history or context.purchase_history.records),
        distributor_stock=DistributorStockSection(
            distributor_id=context.distributor_stock.distributor_id,
            snapshot_date=context.distributor_stock.snapshot_date,
            records=stock or context.distributor_stock.records,
        ),
    )


def _inventory(record: InventoryRecord, units: int) -> InventoryRecord:
    return InventoryRecord.model_validate(
        {**record.model_dump(), "snapshot_available_units": units, "stock_status": stock_status_for_units(units)})


def with_stock(context: RetailerContext, sku_id: str, units: int) -> RetailerContext:
    records = context.distributor_stock.records
    assert any(r.sku_id == sku_id for r in records), sku_id
    return rebuild(context, stock=tuple(_inventory(r, units) if r.sku_id == sku_id else r for r in records))


def with_all_stock(context: RetailerContext, units: int) -> RetailerContext:
    return rebuild(context, stock=tuple(_inventory(r, units) for r in context.distributor_stock.records))


def with_history(context: RetailerContext, sku_id: str, /, **changes: object) -> RetailerContext:
    records = context.purchase_history.records
    assert any(r.sku_id == sku_id for r in records), sku_id
    return rebuild(context, history=tuple(
        PurchaseHistoryRecord.model_validate({**r.model_dump(), **changes}) if r.sku_id == sku_id else r
        for r in records))


def with_preferences(context: RetailerContext, /, **changes: object) -> RetailerContext:
    return rebuild(context, preferences=RetailerPreferences.model_validate(
        {**context.preferences.model_dump(), **changes}))


def with_product(catalogue: Catalogue, sku_id: str, /, **changes: object) -> Catalogue:
    return Catalogue.of(
        Product.model_validate({**p.model_dump(), **changes}) if p.sku_id == sku_id else p
        for p in catalogue.products)
