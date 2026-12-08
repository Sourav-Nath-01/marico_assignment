"""In-stock pack-size alternatives for a SKU the mapped distributor cannot supply.

Only other packs of the *same product* (same ``product_name``) are considered,
e.g. Saffola Gold 5 litre -> Saffola Gold 1 litre. Products are never
substituted across names: the catalogue has no substitution data (Set Wet Hair
Gel and Set Wet Deodorant share a brand and category but are not substitutes).

An alternative is a suggestion that requires the retailer's approval. It never
replaces the original SKU, and no quantity is converted between pack sizes
(10 x 1 litre is not silently turned into 2 x 5 litre); the retailer states the
quantity for the alternative pack.
"""

from __future__ import annotations

from collections.abc import Collection
from enum import StrEnum
from typing import Literal

from pydantic import Field

from app.domain.base import FrozenModel
from app.domain.catalogue import Catalogue
from app.domain.context import DistributorStockSection
from app.domain.errors import InventoryRecordMissingError
from app.domain.models import Product


class AlternativeStatus(StrEnum):
    ALTERNATIVES_AVAILABLE_IN_SNAPSHOT = "ALTERNATIVES_AVAILABLE_IN_SNAPSHOT"
    NO_ALTERNATIVE = "NO_ALTERNATIVE"


class PackOption(FrozenModel):
    """An in-stock pack the retailer could be offered (stock is snapshot stock)."""

    sku_id: str
    display_name: str
    pack_size: str
    available_in_snapshot_units: int = Field(gt=0)
    unit_billing_price_inr: int = Field(gt=0)
    moq_units: int = Field(ge=1)
    retailer_has_purchase_history: bool


class PackAlternatives(FrozenModel):
    original_sku_id: str
    original_display_name: str
    original_available_in_snapshot_units: int = Field(ge=0)
    status: AlternativeStatus
    options: tuple[PackOption, ...] = ()
    requires_retailer_approval: Literal[True] = True
    reason: str


def in_stock_option(
    product: Product, stock: DistributorStockSection, purchased_sku_ids: Collection[str]
) -> PackOption | None:
    """``product`` as an offer if its snapshot stock covers at least its MOQ, else ``None``."""
    record = stock.for_sku(product.sku_id)
    if record is None:
        raise InventoryRecordMissingError(f"distributor {stock.distributor_id} has no record for {product.sku_id}")
    if record.snapshot_available_units < product.moq_units:
        return None
    return PackOption(
        sku_id=product.sku_id,
        display_name=product.display_name,
        pack_size=product.pack_size,
        available_in_snapshot_units=record.snapshot_available_units,
        unit_billing_price_inr=product.distributor_billing_price_inr,
        moq_units=product.moq_units,
        retailer_has_purchase_history=product.sku_id in purchased_sku_ids,
    )


def find_pack_alternatives(
    product: Product,
    catalogue: Catalogue,
    stock: DistributorStockSection,
    purchased_sku_ids: Collection[str] = (),
) -> PackAlternatives:
    """Other in-stock packs of ``product``'s product at the same (mapped) distributor."""
    original = stock.for_sku(product.sku_id)
    if original is None:
        raise InventoryRecordMissingError(f"distributor {stock.distributor_id} has no record for {product.sku_id}")
    options = tuple(
        option
        for other in catalogue.packs_of(product.product_name)
        if other.sku_id != product.sku_id
        and (option := in_stock_option(other, stock, purchased_sku_ids)) is not None
    )
    if options:
        listed = ", ".join(f"{o.display_name} ({o.sku_id}, {o.available_in_snapshot_units} in snapshot)"
                           for o in options)
        reason = (f"{product.display_name} is unavailable at {stock.distributor_id}; other packs of "
                  f"{product.product_name} in the snapshot: {listed}. Offer only with the retailer's approval; "
                  f"the quantity must be restated for the new pack.")
        status = AlternativeStatus.ALTERNATIVES_AVAILABLE_IN_SNAPSHOT
    else:
        reason = (f"{product.display_name} is unavailable at {stock.distributor_id} and no other pack of "
                  f"{product.product_name} is in its snapshot (at least MOQ); no substitute product is proposed.")
        status = AlternativeStatus.NO_ALTERNATIVE
    return PackAlternatives(
        original_sku_id=product.sku_id,
        original_display_name=product.display_name,
        original_available_in_snapshot_units=original.snapshot_available_units,
        status=status,
        options=options,
        reason=reason,
    )
