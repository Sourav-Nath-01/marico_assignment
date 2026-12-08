"""Part 4: quantity normaliser."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.domain.quantity import QuantityRequest, QuantityResult, QuantityStatus, normalize_quantity

S = QuantityStatus


@pytest.fixture
def products(catalogue):
    return lambda *ids: catalogue.select(ids)


def _resolved(result: QuantityResult, sku_id: str, units: int) -> None:
    assert result.status is S.RESOLVED, result.reason
    assert (result.sku_id, result.sellable_units) == (sku_id, units)
    assert result.clarification_required is False and result.options == ()


def _unresolved(result: QuantityResult, status: QuantityStatus) -> None:
    assert result.status is status, result.reason
    assert result.sku_id is None and result.sellable_units is None
    assert result.clarification_required is True


@pytest.mark.parametrize("text", ["10", "10 pieces", "10 pcs", "10 nos", "10 units", "10 packets", "10.0 pieces"])
def test_whole_sellable_units(products, text):
    result = normalize_quantity(text, products("P001"))
    _resolved(result, "P001", 10)
    assert result.selling_unit == "piece"
    assert result.physical_quantity.display == "5 litre"  # 10 x 500 ml, kept separate from the unit count


@pytest.mark.parametrize("text, units", [("1 dozen", 12), ("2 darjan", 24), ("1.5 dozen", 18), ("3 doz", 36)])
def test_dozen_for_piece_skus(products, text, units):
    _resolved(normalize_quantity(text, products("P001")), "P001", units)


@pytest.mark.parametrize("sku_id", ["P006", "P007", "P008", "P011"])  # 1-litre pack, 5-litre pack, sachet
def test_dozen_is_refused_for_non_piece_skus(products, sku_id):
    result = normalize_quantity("1 dozen", products(sku_id))
    _unresolved(result, S.UNIT_CONFLICT)
    assert "not per piece" in result.reason


def test_fractional_dozen_that_is_not_whole_pieces_is_refused(products):
    _unresolved(normalize_quantity("1.1 dozen", products("P001")), S.INVALID_QUANTITY)


# -- Saffola Gold -----------------------------------------------------------------


def test_10_litres_of_saffola_gold_is_ambiguous_packaging(products):
    result = normalize_quantity("10 litres", products("P006", "P007"))
    _unresolved(result, S.AMBIGUOUS_PACKAGING)
    assert [(o.sku_id, o.sellable_units) for o in result.options] == [("P006", 10), ("P007", 2)]
    assert result.physical_quantity.amount == 10_000 and result.physical_quantity.unit == "ml"
    assert "ask which pack" in result.reason


@pytest.mark.parametrize("text", ["10 x 1 litre", "10 × 1-litre packs", "10x1L", "10 packs of 1 litre"])
def test_10_x_1_litre_packs(products, text):
    result = normalize_quantity(text, products("P006", "P007"))
    _resolved(result, "P006", 10)
    assert result.physical_quantity.amount == 10_000


@pytest.mark.parametrize("text", ["2 x 5 litre", "2 × 5-litre packs", "2 packs of 5 l"])
def test_2_x_5_litre_packs(products, text):
    result = normalize_quantity(text, products("P006", "P007"))
    _resolved(result, "P007", 2)
    assert result.physical_quantity.display == "10 litre"  # same volume, different sellable count


def test_count_without_pack_is_ambiguous_for_multi_pack_products(products):
    result = normalize_quantity("10", products("P006", "P007"))
    _unresolved(result, S.AMBIGUOUS_PACKAGING)
    assert [(o.sku_id, o.sellable_units) for o in result.options] == [("P006", 10), ("P007", 10)]


def test_candidates_from_several_products_must_be_resolved_first(products):
    _unresolved(normalize_quantity("10", products("P006", "P008")), S.AMBIGUOUS_PRODUCT)


# -- boxes and unknown units -----------------------------------------------------------


@pytest.mark.parametrize("text", ["2 boxes", "1 box", "3 cartons", "1 peti", "2 cases", "1 dabba", "1.5 boxes"])
def test_container_units_are_never_converted(products, text):
    result = normalize_quantity(text, products("P001"))
    _unresolved(result, S.UNIT_UNKNOWN)
    assert "no case-pack data" in result.reason


def test_unrecognised_unit_is_unknown(products):
    _unresolved(normalize_quantity("3 bottles", products("P001")), S.UNIT_UNKNOWN)


# -- invalid quantities ------------------------------------------------------------------


@pytest.mark.parametrize("text", ["1.5 pieces", "2.5", "0.5 packs"])
def test_fractional_sellable_units_are_rejected(products, text):
    result = normalize_quantity(text, products("P001"))
    _unresolved(result, S.INVALID_QUANTITY)
    assert "never rounded" in result.reason


@pytest.mark.parametrize("text", ["0", "0 pieces", "-3", "-2 pieces", "-1 dozen", "0 litres"])
def test_zero_and_negative_quantities_are_rejected(products, text):
    _unresolved(normalize_quantity(text, products("P001")), S.INVALID_QUANTITY)


def test_structured_request_is_validated_the_same_way(products):
    _resolved(normalize_quantity(QuantityRequest(amount=Decimal("4"), unit="Pieces"), products("P002")), "P002", 4)
    _unresolved(normalize_quantity(QuantityRequest(amount=Decimal("-4")), products("P002")), S.INVALID_QUANTITY)


# -- conflicting units ------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, skus",
    [
        ("2 x 5 litre", ("P006",)),           # 5-litre pack asked of the 1-litre SKU
        ("10 x 2 litre", ("P006", "P007")),   # no 2-litre pack exists
        ("10 litres", ("P009", "P010")),      # litres of a product sold by weight
        ("500 g", ("P001",)),                 # grams of a product sold by volume
        ("5 sachets", ("P001",)),             # sachets of a piece SKU
        ("10 pieces litres", ("P001",)),      # two different units at once
    ],
)
def test_conflicting_units_are_rejected(products, text, skus):
    _unresolved(normalize_quantity(text, products(*skus)), S.UNIT_CONFLICT)


def test_sachets_of_a_sachet_sku(products):
    _resolved(normalize_quantity("5 sachets", products("P011")), "P011", 5)


# -- physical quantities -----------------------------------------------------------------


def test_physical_quantity_converts_only_to_whole_packs(products):
    result = normalize_quantity("1 litre", products("P001"))  # 2 x 500 ml
    _resolved(result, "P001", 2)
    assert result.conversion_explanation == (
        "1 litre (1000 ml) / 500 ml per pack = 2 packs of Parachute Coconut Oil 500 ml (P001): exact"
    )
    partial = normalize_quantity("1.2 litre", products("P001"))
    _unresolved(partial, S.QUANTITY_UNCLEAR)  # fractional sellable pack
    assert "2.4" in partial.reason and partial.physical_quantity.amount == 1200


def test_kilograms_and_grams(products):
    _resolved(normalize_quantity("2 kg", products("P009")), "P009", 4)       # 4 x 500 g
    _resolved(normalize_quantity("1000 g", products("P010")), "P010", 1)


# -- physical-volume conversion: the structured result ---------------------------------


def test_volume_conversion_returns_the_full_structured_result(products):
    """Parachute 500 ml + "1 litre" -> 2 packs, with every field the agent needs."""
    result = normalize_quantity("1 litre", products("P001"))
    _resolved(result, "P001", 2)
    assert result.original_text == "1 litre"
    assert (result.requested.amount, result.requested.unit, result.requested.pack_size) == (Decimal("1"), "litre", None)
    assert (result.physical_quantity.amount, result.physical_quantity.unit) == (1000, "ml")
    assert result.selling_unit == "piece"
    assert "1000 ml" in result.conversion_explanation and "500 ml per pack = 2 packs" in result.conversion_explanation
    assert result.retailer_confirmation_required is True
    assert "read the converted quantity back" in result.reason


@pytest.mark.parametrize(
    "text, sku_id, units, physical",
    [
        ("1 litre", "P001", 2, 1000),     # 1000 / 500 ml
        ("1000 ml", "P003", 1, 1000),     # 1000 / 1 litre
        ("2 litres", "P002", 10, 2000),   # 2000 / 200 ml
        ("500 ml", "P013", 10, 500),      # 500 / 50 ml
        ("15 litres", "P007", 3, 15000),  # 15000 / 5 litre
        ("1 kg", "P014", 4, 1000),        # 1000 / 250 g
        ("2 kg", "P009", 4, 2000),        # 2000 / 500 g
        ("400 g", "P011", 10, 400),       # 400 / 40 g sachet
    ],
)
def test_explicit_volume_or_weight_of_a_unique_sku_converts_exactly(products, text, sku_id, units, physical):
    result = normalize_quantity(text, products(sku_id))
    _resolved(result, sku_id, units)
    assert result.physical_quantity.amount == physical
    assert result.retailer_confirmation_required is True


def test_direct_counts_need_no_conversion_confirmation(products):
    for text, sku_ids, sku_id, units in [("10", ("P001",), "P001", 10), ("10 x 1 litre", ("P006", "P007"), "P006", 10),
                                         ("2 packs of 5 l", ("P006", "P007"), "P007", 2)]:
        result = normalize_quantity(text, products(*sku_ids))
        _resolved(result, sku_id, units)
        assert result.retailer_confirmation_required is False
        assert result.conversion_explanation.endswith("as stated; no conversion")


def test_dozen_conversion_needs_confirmation(products):
    result = normalize_quantity("1 dozen", products("P001"))
    _resolved(result, "P001", 12)
    assert result.retailer_confirmation_required is True
    assert result.conversion_explanation == "1 dozen = 12 pieces"


@pytest.mark.parametrize("text, packs", [("750 ml", "1.5"), ("1.2 litre", "2.4"), ("1.25 l", "2.5"), ("100 ml", "0.2")])
def test_volume_that_is_not_whole_packs_is_quantity_unclear(products, text, packs):
    result = normalize_quantity(text, products("P001"))  # 500 ml pack
    _unresolved(result, S.QUANTITY_UNCLEAR)
    assert f"{packs} x 500 ml packs" in result.reason and "never rounded" in result.reason
    assert result.conversion_explanation.endswith("not a whole number")
    assert result.retailer_confirmation_required is False
    assert result.original_text == text and result.requested.unit is not None


def test_volume_below_one_base_unit_is_quantity_unclear(products):
    _unresolved(normalize_quantity("0.5 ml", products("P001")), S.QUANTITY_UNCLEAR)


def test_saffola_gold_10_litres_is_ambiguous_packaging_not_converted(products):
    result = normalize_quantity("10 litres", products("P006", "P007"))
    _unresolved(result, S.AMBIGUOUS_PACKAGING)
    assert result.physical_quantity.amount == 10_000
    assert result.retailer_confirmation_required is False and result.conversion_explanation is None


@pytest.mark.parametrize(
    "text, sku_ids, options",
    [
        ("3 litres", ("P006", "P007"), [("P006", 3)]),        # only 1 litre divides; still not chosen
        ("1 litre", ("P001", "P002", "P003"), [("P002", 5), ("P001", 2), ("P003", 1)]),  # exact 1-litre pack not chosen
        ("200 ml", ("P012", "P013"), [("P013", 4), ("P012", 2)]),                # Livon Serum 50 ml / 100 ml
        ("1.5 litre", ("P006", "P007"), []),                                     # no pack divides it
    ],
)
def test_volume_never_chooses_between_skus(products, text, sku_ids, options):
    result = normalize_quantity(text, products(*sku_ids))
    _unresolved(result, S.AMBIGUOUS_PACKAGING)
    assert [(o.sku_id, o.sellable_units) for o in result.options] == options
    assert "ask which pack" in result.reason


def test_volume_against_several_products_is_ambiguous_product(products):
    _unresolved(normalize_quantity("1 litre", products("P006", "P008")), S.AMBIGUOUS_PRODUCT)


def test_box_is_unit_unknown_even_with_a_unique_sku(products):
    result = normalize_quantity("1 box", products("P003"))
    _unresolved(result, S.UNIT_UNKNOWN)
    assert result.physical_quantity is None and result.retailer_confirmation_required is False


@pytest.mark.parametrize("text, sku_id", [("1 litre", "P009"), ("500 g", "P001"), ("2 kg", "P015"), ("250 ml", "P014")])
def test_volume_and_weight_are_not_interchangeable(products, text, sku_id):
    _unresolved(normalize_quantity(text, products(sku_id)), S.UNIT_CONFLICT)


def test_structured_request_keeps_the_original_text(products):
    request = QuantityRequest(amount=Decimal("1"), unit="litre")
    result = normalize_quantity(request, products("P001"), original_text="ek litre")
    _resolved(result, "P001", 2)
    assert result.original_text == "ek litre" and result.requested == request


def test_unparseable_text_keeps_the_original_text_and_no_request(products):
    result = normalize_quantity("same as last time", products("P001"))
    _unresolved(result, S.QUANTITY_UNCLEAR)
    assert result.original_text == "same as last time" and result.requested is None


def test_result_invariants_for_conversion_confirmation():
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="not confirmation"):
        QuantityResult(status=S.QUANTITY_UNCLEAR, candidate_sku_ids=("P001",), clarification_required=True,
                       retailer_confirmation_required=True, reason="x")
    with pytest.raises(ValidationError, match="explains how"):
        QuantityResult(status=S.RESOLVED, candidate_sku_ids=("P001",), sku_id="P001", sellable_units=2,
                       clarification_required=False, reason="x")


# -- unclear requests ---------------------------------------------------------------------


@pytest.mark.parametrize("text", ["a few more than last time", "same as last time", "", "some", "10 of them please"])
def test_unclear_quantities_are_not_inferred(products, text):
    result = normalize_quantity(text, products("P001"))
    _unresolved(result, S.QUANTITY_UNCLEAR)


def test_normaliser_needs_candidates():
    with pytest.raises(ValueError):
        normalize_quantity("10", [])
