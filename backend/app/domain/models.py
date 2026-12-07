"""Domain models for the synthetic reference data.

These are plain, immutable value objects. They validate field-level rules;
cross-record rules (foreign keys, counts, consistency between sheets) are
enforced by the database schema and checked by ``app.data.validator``.

Naming deliberately reflects what the data *is*:

* inventory quantities are a snapshot (``snapshot_available_units``), not
  real-time stock;
* purchase-history rows are per retailer-SKU *summaries*
  (``history_record_id``), not order transactions, and their age field is
  relative to the snapshot date (``days_since_last_order_at_snapshot``);
* ``cross_sell_tag`` is an unverified historical hint, not a fact.
"""

from __future__ import annotations

import re
from datetime import date, time
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

# Non-empty text with no leading/trailing whitespace.
Text = Annotated[str, Field(min_length=1, pattern=r"^\S(?:[\s\S]*\S)?$")]


class StockStatus(StrEnum):
    AVAILABLE = "Available"
    LOW_STOCK = "Low stock"
    OUT_OF_STOCK = "Out of stock"


# Stock bands observed in the synthetic dataset (also enforced in schema.sql and
# checked by validator V13): 0 = Out of stock, 1-15 = Low stock, >= 16 = Available.
LOW_STOCK_MAX_UNITS = 15


def stock_status_for_units(units: int) -> StockStatus:
    """The only stock status consistent with ``units`` under the dataset's bands."""
    if units < 0:
        raise ValueError("stock units cannot be negative")
    if units == 0:
        return StockStatus.OUT_OF_STOCK
    if units <= LOW_STOCK_MAX_UNITS:
        return StockStatus.LOW_STOCK
    return StockStatus.AVAILABLE


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# --------------------------------------------------------------------------
# Pack sizes
# --------------------------------------------------------------------------

_PACK_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ml|l|litre|litres|liter|liters|g|kg)\s*$", re.I)
_PACK_UNIT_FACTORS = {
    "ml": ("ml", 1), "l": ("ml", 1000), "litre": ("ml", 1000), "litres": ("ml", 1000),
    "liter": ("ml", 1000), "liters": ("ml", 1000), "g": ("g", 1), "kg": ("g", 1000),
}


def parse_pack_size(label: str) -> tuple[int, Literal["ml", "g"]]:
    """Normalise a pack-size label to (quantity, base unit).

    ``"500 ml" -> (500, "ml")``, ``"1 litre" -> (1000, "ml")``,
    ``"1 kg" -> (1000, "g")``. Raises ``ValueError`` for anything else, so an
    unexpected label in the workbook stops the load instead of being guessed.
    """
    match = _PACK_SIZE_RE.match(label)
    if not match:
        raise ValueError(f"unrecognised pack size {label!r}")
    amount, unit = match.groups()
    base_unit, factor = _PACK_UNIT_FACTORS[unit.lower()]
    quantity = float(amount) * factor
    if not quantity.is_integer() or quantity <= 0:
        raise ValueError(f"pack size {label!r} does not normalise to a positive whole {base_unit} amount")
    return int(quantity), base_unit  # type: ignore[return-value]


# --------------------------------------------------------------------------
# Reference entities
# --------------------------------------------------------------------------


class Retailer(_Model):
    retailer_id: Text
    retailer_name: Text
    city: Text
    state: Text
    preferred_language: Text
    outlet_type: Text
    retailer_segment: Text
    distributor_id: Text  # the ONLY distributor used for this retailer's stock checks
    synthetic_contact_id: Text
    estimated_monthly_sales_inr: int = Field(ge=0)


class Product(_Model):
    sku_id: Text
    brand: Text
    product_name: Text
    pack_size: Text  # label as supplied, e.g. "500 ml"
    pack_quantity: int = Field(gt=0)  # normalised, e.g. 500 / 1000
    pack_unit: Literal["ml", "g"]
    category: Text
    mrp_inr: int = Field(gt=0)  # reference only - never used for order value
    distributor_billing_price_inr: int = Field(gt=0)
    selling_unit: Text
    moq_units: int = Field(ge=1)

    @model_validator(mode="after")
    def _billing_price_not_above_mrp(self) -> Product:
        if self.distributor_billing_price_inr > self.mrp_inr:
            raise ValueError("distributor_billing_price_inr cannot exceed mrp_inr")
        return self

    @model_validator(mode="after")
    def _pack_fields_agree(self) -> Product:
        parsed = parse_pack_size(self.pack_size)  # raises ValueError for an unknown label
        if parsed != (self.pack_quantity, self.pack_unit):
            raise ValueError(
                f"pack_size {self.pack_size!r} means {parsed[0]} {parsed[1]}, "
                f"but pack_quantity/pack_unit are {self.pack_quantity} {self.pack_unit}"
            )
        return self

    @property
    def display_name(self) -> str:
        return f"{self.product_name} {self.pack_size}"

    def order_value_inr(self, quantity_units: int) -> int:
        """Value of ``quantity_units`` sellable units at the distributor billing price.

        MRP is reference information only and is never used here. Quantities
        are whole sellable units (pieces / packs / sachets as per
        ``selling_unit``); no box or case conversion exists in the data.
        """
        if isinstance(quantity_units, bool) or not isinstance(quantity_units, int):
            raise TypeError("quantity_units must be an int")
        if quantity_units < 1:
            raise ValueError("quantity_units must be at least 1")
        return self.distributor_billing_price_inr * quantity_units


class PurchaseHistoryRecord(_Model):
    """One retailer-SKU purchase summary (NOT an order transaction).

    The source column ``Transaction_ID`` is kept as ``history_record_id`` for
    traceability only. There are no order-level groupings, delivered
    quantities or prices paid, and quantities describe past purchases - not
    the retailer's current shelf stock.
    """

    history_record_id: Text
    retailer_id: Text
    sku_id: Text
    last_order_date: date
    last_order_quantity_units: int = Field(gt=0)
    previous_order_quantity_units: int = Field(ge=0)
    average_monthly_quantity_units: int = Field(ge=0)
    days_since_last_order_at_snapshot: int = Field(ge=0)

    def age_days(self, as_of: date) -> int:
        """Days between this SKU's last order and ``as_of``."""
        return (as_of - self.last_order_date).days


class InventoryRecord(_Model):
    """Distributor stock for one SKU as of ``snapshot_date`` (not real-time)."""

    distributor_id: Text
    sku_id: Text
    snapshot_available_units: int = Field(ge=0)
    stock_status: StockStatus
    snapshot_date: date

    @model_validator(mode="after")
    def _status_matches_quantity(self) -> InventoryRecord:
        expected = stock_status_for_units(self.snapshot_available_units)
        if self.stock_status is not expected:
            raise ValueError(
                f"{self.snapshot_available_units} units must have stock_status {expected.value!r}, "
                f"not {self.stock_status.value!r} (0 = Out of stock, 1-{LOW_STOCK_MAX_UNITS} = Low stock, "
                f">= {LOW_STOCK_MAX_UNITS + 1} = Available)"
            )
        return self


class RetailerPreferences(_Model):
    retailer_id: Text
    calling_window_start: time
    calling_window_end: time
    preferred_language: Text
    preferred_brands: tuple[Text, ...] = Field(min_length=1)
    purchase_frequency_days: int = Field(gt=0)
    typical_order_value_inr: int = Field(ge=0)
    cross_sell_tag: Text  # historical hint - validate against history before use
    do_not_call: bool

    @model_validator(mode="after")
    def _window_is_ordered(self) -> RetailerPreferences:
        if self.calling_window_start >= self.calling_window_end:
            raise ValueError("calling window start must be before its end")
        return self


class CallScenario(_Model):
    scenario_id: Text
    scenario_name: Text
    retailer_statement_or_setup: Text
    expected_agent_behaviour: Text
    pass_criteria: Text
