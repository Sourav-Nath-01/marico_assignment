"""Illustrative order-value estimates.

    Line value = Distributor_Billing_Price_INR x sellable SKU units

* MRP is reference information only and is never used for order value.
* No discounts, taxes, schemes, margins or delivery charges exist in the data,
  so none are applied or invented.
* All amounts are whole rupees (every source price is a whole rupee), so the
  arithmetic is exact integer arithmetic.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Literal

from pydantic import Field, computed_field, model_validator

from app.domain.base import FrozenModel
from app.domain.models import Product
from app.domain.quantity import require_sellable_units

PRICE_BASIS = "Distributor_Billing_Price_INR"
PRICING_NOTE = (
    "Illustrative value at the distributor billing price. No discounts, taxes, schemes, margins "
    "or delivery charges are applied; MRP is not used."
)


class LineEstimate(FrozenModel):
    sku_id: str
    display_name: str
    unit_billing_price_inr: int = Field(gt=0)
    quantity_units: int = Field(gt=0)
    line_value_inr: int = Field(gt=0)
    price_basis: Literal["Distributor_Billing_Price_INR"] = PRICE_BASIS

    @computed_field  # type: ignore[prop-decorator]
    @property
    def note(self) -> str:
        return PRICING_NOTE

    @model_validator(mode="after")
    def _arithmetic(self) -> LineEstimate:
        if self.line_value_inr != self.unit_billing_price_inr * self.quantity_units:
            raise ValueError("line value must equal billing price x quantity")
        return self


def estimate_line(product: Product, quantity_units: int) -> LineEstimate:
    """Illustrative line value of ``quantity_units`` sellable units of ``product``."""
    require_sellable_units(quantity_units, name="quantity_units")
    return LineEstimate(
        sku_id=product.sku_id,
        display_name=product.display_name,
        unit_billing_price_inr=product.distributor_billing_price_inr,
        quantity_units=quantity_units,
        line_value_inr=product.order_value_inr(quantity_units),
    )


def estimate_total(lines: Iterable[LineEstimate]) -> int:
    """Sum of line values (illustrative; nothing is added or deducted)."""
    return sum(line.line_value_inr for line in lines)
