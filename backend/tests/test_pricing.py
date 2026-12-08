"""Part 6: pricing engine."""

from __future__ import annotations

import pytest

from app.domain.errors import InvalidQuantityError
from app.domain.models import Product
from app.domain.pricing import PRICE_BASIS, LineEstimate, estimate_line, estimate_total


def test_line_uses_the_distributor_billing_price(catalogue):
    line = estimate_line(catalogue.require("P001"), 10)  # MRP 220, billing 176
    assert (line.unit_billing_price_inr, line.quantity_units, line.line_value_inr) == (176, 10, 1760)
    assert line.price_basis == PRICE_BASIS == "Distributor_Billing_Price_INR"


@pytest.mark.parametrize("quantity", [1, 7, 25, 180])
def test_line_value_is_billing_price_times_units_for_every_sku(catalogue, quantity):
    for product in catalogue.products:
        line = estimate_line(product, quantity)
        assert line.line_value_inr == product.distributor_billing_price_inr * quantity
        assert line.line_value_inr != product.mrp_inr * quantity  # billing is below MRP for every SKU


def test_mrp_is_never_used(catalogue):
    product = catalogue.require("P007")
    repriced = Product.model_validate({**product.model_dump(), "mrp_inr": product.mrp_inr * 3})
    assert estimate_line(repriced, 4) == estimate_line(product, 4)
    rebilled = Product.model_validate({**product.model_dump(), "distributor_billing_price_inr": 500})
    assert estimate_line(rebilled, 4).line_value_inr == 2000


def test_no_discounts_taxes_or_charges_exist(catalogue):
    fields = set(LineEstimate.model_fields)
    assert not {f for f in fields if any(w in f for w in ("discount", "tax", "scheme", "margin", "delivery"))}
    note = estimate_line(catalogue.require("P001"), 1).note
    assert "No discounts, taxes, schemes, margins or delivery charges" in note and "MRP is not used" in note


@pytest.mark.parametrize("bad", [0, -1, 1.5, True, "3", None])
def test_invalid_quantities_are_rejected(catalogue, bad):
    with pytest.raises(InvalidQuantityError):
        estimate_line(catalogue.require("P001"), bad)  # type: ignore[arg-type]


def test_total_is_the_exact_sum_of_lines(catalogue):
    lines = [estimate_line(catalogue.require("P010"), 7), estimate_line(catalogue.require("P020"), 7),
             estimate_line(catalogue.require("P002"), 6)]
    assert estimate_total(lines) == 1960 + 1400 + 504 == 3864
    assert estimate_total([]) == 0


def test_line_estimate_refuses_inconsistent_arithmetic():
    with pytest.raises(ValueError):
        LineEstimate(sku_id="P001", display_name="x", unit_billing_price_inr=176, quantity_units=2, line_value_inr=999)
