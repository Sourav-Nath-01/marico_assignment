"""The product catalogue as an immutable, validated collection."""

from __future__ import annotations

from collections.abc import Iterable

from pydantic import Field, model_validator

from app.domain.base import FrozenModel
from app.domain.errors import UnknownSkuError
from app.domain.models import Product


def pack_order(product: Product) -> tuple[str, int, str]:
    """Stable ordering of packs: by unit, then size, then SKU ID."""
    return product.pack_unit, product.pack_quantity, product.sku_id


class Catalogue(FrozenModel):
    """All catalogue products, kept in SKU ID order."""

    products: tuple[Product, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_and_ordered(self) -> Catalogue:
        ids = [p.sku_id for p in self.products]
        if len(set(ids)) != len(ids):
            raise ValueError("catalogue SKU IDs must be unique")
        if ids != sorted(ids):
            raise ValueError("catalogue products must be ordered by SKU ID")
        return self

    @classmethod
    def of(cls, products: Iterable[Product]) -> Catalogue:
        return cls(products=tuple(sorted(products, key=lambda p: p.sku_id)))

    @property
    def sku_ids(self) -> tuple[str, ...]:
        return tuple(p.sku_id for p in self.products)

    def get(self, sku_id: str) -> Product | None:
        return next((p for p in self.products if p.sku_id == sku_id), None)

    def require(self, sku_id: str) -> Product:
        product = self.get(sku_id)
        if product is None:
            raise UnknownSkuError(f"SKU {sku_id!r} is not in the product catalogue")
        return product

    def select(self, sku_ids: Iterable[str]) -> tuple[Product, ...]:
        """The given SKUs (each must exist), in catalogue order."""
        wanted = set(sku_ids)
        for sku_id in sorted(wanted):
            self.require(sku_id)
        return tuple(p for p in self.products if p.sku_id in wanted)

    def packs_of(self, product_name: str) -> tuple[Product, ...]:
        """Every pack of one product (same ``product_name``), smallest first."""
        return tuple(sorted((p for p in self.products if p.product_name == product_name), key=pack_order))
