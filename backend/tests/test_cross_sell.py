"""Part 8: cross-sell validation against purchase history and stock."""

from __future__ import annotations

from collections import Counter

import pytest
from context_builders import with_history, with_preferences, with_stock

from app.domain.cross_sell import (
    TAG_RULES,
    CrossSellStatus,
    TagKind,
    check_rules_against,
    evaluate_cross_sell,
    rules_by_tag,
)
from app.domain.recommendations import recommend

ALL_RETAILERS = [f"R{i:03d}" for i in range(1, 101)]
PERSONAL_CARE_TAG = "Livon / Set Wet personal care cross-sell"
LIVON, SET_WET = ("P012", "P013"), ("P014", "P015")


def test_every_dataset_tag_has_an_explicit_rule(conn, catalogue):
    tags = {r[0] for r in conn.execute("SELECT DISTINCT cross_sell_tag FROM retailer_preferences")}
    assert tags == set(rules_by_tag())
    check_rules_against(catalogue)  # every SKU named by a rule exists


def test_contradictory_tag_generates_nothing(context_for, catalogue):
    """R039 is tagged 'Saffola Gold replenishment' but has no Saffola Gold history."""
    ctx = context_for("R039")
    assert not {"P006", "P007"} & set(ctx.purchase_history.sku_ids)
    result = evaluate_cross_sell(ctx, catalogue)
    assert result.status is CrossSellStatus.CONTRADICTED_BY_HISTORY
    assert result.offer is None and result.evidence_sku_ids == ()
    assert "no record of P006 Saffola Gold 1 litre, P007 Saffola Gold 5 litre" in result.reason
    assert recommend(ctx, catalogue).cross_sell == result


def test_replenishment_tag_supported_by_history_is_not_a_cross_sell(context_for, catalogue):
    result = evaluate_cross_sell(context_for("R005"), catalogue)
    assert result.status is CrossSellStatus.NOT_A_CROSS_SELL and result.offer is None
    assert set(result.evidence_sku_ids) <= {"P006", "P007"} and result.evidence_sku_ids


def test_no_opportunity_tag_is_respected(context_for, catalogue):
    result = evaluate_cross_sell(context_for("R002"), catalogue)
    assert (result.tag, result.status, result.offer) == ("No clear opportunity", CrossSellStatus.NO_OPPORTUNITY_TAG, None)


def test_trade_up_offers_the_500_ml_pack_to_a_200_ml_buyer(context_for, catalogue):
    ctx = context_for("R011")
    assert "P002" in ctx.purchase_history.sku_ids and "P001" not in ctx.purchase_history.sku_ids
    result = evaluate_cross_sell(ctx, catalogue)
    assert result.status is CrossSellStatus.OPPORTUNITY
    assert result.evidence_sku_ids == ("P002",)
    assert [o.sku_id for o in result.offer.options] == ["P001"]
    assert result.offer.requires_retailer_approval and not result.offer.clarification_required
    assert (result.target_level, result.target_name) == ("sku", "Parachute Coconut Oil 500 ml")
    assert result.offer.clarify is None


def test_trade_up_is_not_offered_to_a_retailer_already_buying_500_ml(context_for, catalogue):
    result = evaluate_cross_sell(context_for("R022"), catalogue)
    assert result.status is CrossSellStatus.ALREADY_PURCHASED and result.offer is None


def test_trade_up_needs_the_200_ml_parachute_coconut_oil_specifically(context_for, catalogue):
    result = evaluate_cross_sell(context_for("R031"), catalogue)  # tagged trade-up, no P002 history
    assert "P002" not in context_for("R031").purchase_history.sku_ids
    assert result.status is CrossSellStatus.CONTRADICTED_BY_HISTORY


def test_product_already_purchased_is_never_a_new_cross_sell(context_for, catalogue):
    ctx = context_for("R010")  # tagged Saffola Oats, already buys Saffola Oats
    assert {"P009", "P010"} & set(ctx.purchase_history.sku_ids)
    assert evaluate_cross_sell(ctx, catalogue).status is CrossSellStatus.ALREADY_PURCHASED


def test_oats_offer_lists_both_in_stock_packs_for_the_retailer_to_choose(context_for, catalogue):
    result = evaluate_cross_sell(context_for("R057"), catalogue)
    assert result.status is CrossSellStatus.OPPORTUNITY and result.offer.target_name == "Saffola Oats"
    assert result.offer.target_level == "product"
    assert [o.sku_id for o in result.offer.options] == ["P009", "P010"] and result.offer.clarification_required
    assert result.offer.clarify == "pack_size"


def test_offer_requires_stock_at_the_mapped_distributor(context_for, catalogue):
    ctx = context_for("R011")
    result = evaluate_cross_sell(with_stock(ctx, "P001", 0), catalogue)
    assert result.status is CrossSellStatus.TARGET_UNAVAILABLE and result.offer is None
    assert ctx.distributor_id in result.reason


@pytest.mark.parametrize("retailer_id", ["R003", "R051", "R065", "R084", "R091", "R096", "R097", "R098"])
def test_personal_care_offer_skips_products_already_bought(context_for, catalogue, retailer_id):
    ctx = context_for(retailer_id)
    bought = set(ctx.purchase_history.sku_ids)
    result = evaluate_cross_sell(ctx, catalogue)
    assert result.status is CrossSellStatus.OPPORTUNITY
    offered = {o.sku_id for o in result.offer.options}
    assert not offered & bought
    assert result.offer.target_name not in {catalogue.require(s).brand for s in bought}


# -- Livon / Set Wet: explicit brand-complement rule ------------------------------------------


def _bought(ctx, sku_ids):
    return sorted(set(ctx.purchase_history.sku_ids) & set(sku_ids))


@pytest.mark.parametrize("retailer_id", ["R065", "R084", "R097", "R098"])
def test_livon_without_set_wet_targets_set_wet(context_for, catalogue, retailer_id):
    ctx = context_for(retailer_id)
    assert _bought(ctx, LIVON) and not _bought(ctx, SET_WET)
    result = evaluate_cross_sell(ctx, catalogue)
    assert result.status is CrossSellStatus.OPPORTUNITY and result.kind is TagKind.BRAND_COMPLEMENT
    assert (result.target_level, result.target_name) == ("brand", "Set Wet")
    assert result.evidence_sku_ids == tuple(_bought(ctx, LIVON))  # only Livon records are evidence
    assert {e.brand for e in result.evidence} == {"Livon"}
    livon = ", ".join(f"{s} {catalogue.require(s).display_name}" for s in _bought(ctx, LIVON))
    assert result.eligibility[:2] == (f"history includes Livon: {livon}", "history has no record of Set Wet")
    assert [a.sku_id for a in result.target_availability] == list(SET_WET)
    # Set Wet has two products (hair gel, deodorant) and no SKU evidence points to either: ask, never pick.
    assert [o.sku_id for o in result.offer.options] == list(SET_WET)
    assert result.offer.clarification_required and result.offer.clarify == "product"
    assert "ask the retailer which product; none is chosen for them" in result.reason


@pytest.mark.parametrize("retailer_id", ["R051", "R091", "R096"])
def test_set_wet_without_livon_targets_livon(context_for, catalogue, retailer_id):
    ctx = context_for(retailer_id)
    assert _bought(ctx, SET_WET) and not _bought(ctx, LIVON)
    result = evaluate_cross_sell(ctx, catalogue)
    assert result.status is CrossSellStatus.OPPORTUNITY
    assert (result.target_level, result.target_name) == ("brand", "Livon")
    assert {e.brand for e in result.evidence} == {"Set Wet"}
    assert "history has no record of Livon" in result.eligibility
    # Livon Serum comes in 100 ml and 50 ml: one product, two packs -> ask the pack size.
    assert [o.sku_id for o in result.offer.options] == list(LIVON)
    assert result.offer.clarification_required and result.offer.clarify == "pack_size"


def test_single_offerable_target_sku_needs_no_clarification(context_for, catalogue):
    """R003 (Set Wet buyer, D001): Livon Serum 100 ml is out of stock, 50 ml is the only option."""
    result = evaluate_cross_sell(context_for("R003"), catalogue)
    assert result.status is CrossSellStatus.OPPORTUNITY and result.target_name == "Livon"
    assert [(a.sku_id, a.available_in_snapshot_units, a.offerable) for a in result.target_availability] == [
        ("P012", 0, False), ("P013", 49, True)]
    assert [o.sku_id for o in result.offer.options] == ["P013"]
    assert not result.offer.clarification_required and result.offer.clarify is None


@pytest.mark.parametrize("retailer_id", ["R004", "R013", "R016", "R017", "R024", "R027", "R068", "R082", "R092"])
def test_both_brands_bought_generates_no_cross_sell(context_for, catalogue, retailer_id):
    ctx = context_for(retailer_id)
    result = evaluate_cross_sell(ctx, catalogue)
    assert result.status is CrossSellStatus.ALREADY_PURCHASED and result.offer is None
    assert {e.brand for e in result.evidence} == {"Livon", "Set Wet"}
    assert set(result.evidence_sku_ids) == set(_bought(ctx, LIVON + SET_WET))
    assert "history already includes both Livon and Set Wet" in result.reason


@pytest.mark.parametrize("retailer_id", ["R029", "R060"])
def test_neither_brand_bought_is_not_inferred_from_other_personal_care(context_for, catalogue, retailer_id):
    ctx = context_for(retailer_id)
    assert not _bought(ctx, LIVON + SET_WET) and "P016" in ctx.purchase_history.sku_ids  # Parachute Hair Cream
    result = evaluate_cross_sell(ctx, catalogue)
    assert result.status is CrossSellStatus.CONTRADICTED_BY_HISTORY and result.offer is None
    assert result.evidence == () and result.target_name is None
    assert "history has no Livon or Set Wet purchase" in result.reason
    assert "P016 Parachute Hair Cream 100 g) are not evidence for this rule" in result.reason


def test_brand_target_unavailable_when_no_target_sku_is_in_stock(context_for, catalogue):
    ctx = context_for("R065")  # Livon buyer at D007 -> Set Wet
    result = evaluate_cross_sell(with_stock(with_stock(ctx, "P014", 0), "P015", 0), catalogue)
    assert result.status is CrossSellStatus.TARGET_UNAVAILABLE and result.offer is None
    assert result.target_name == "Set Wet" and result.evidence_sku_ids == ("P012", "P013")
    assert "Set Wet is not in stock (at least MOQ) in the D007 snapshot of 2026-11-20" in result.reason


def test_brand_complement_is_symmetric_without_priority(context_for, catalogue):
    """Swap which brand R065 has bought: the target flips; no brand is preferred."""
    ctx = context_for("R065")  # buys P012 and P013 (Livon)
    swapped = with_history(with_history(ctx, "P012", sku_id="P014"), "P013", sku_id="P015")
    result = evaluate_cross_sell(swapped, catalogue)
    assert result.status is CrossSellStatus.OPPORTUNITY and result.target_name == "Livon"
    assert [o.sku_id for o in result.offer.options] == list(LIVON)
    both = with_history(ctx, "P013", sku_id="P014")
    assert evaluate_cross_sell(both, catalogue).status is CrossSellStatus.ALREADY_PURCHASED


def test_every_offer_offers_all_in_stock_target_skus(context_for, catalogue):
    """No arbitrary target priority: every offerable target SKU is listed, in SKU order."""
    for rid in ALL_RETAILERS:
        result = evaluate_cross_sell(context_for(rid), catalogue)
        if result.offer is None:
            continue
        offerable = [a.sku_id for a in result.target_availability if a.offerable]
        assert [o.sku_id for o in result.offer.options] == offerable, rid
        assert result.offer.clarification_required == (len(offerable) > 1)


def test_every_opportunity_exposes_evidence_target_eligibility_availability_clarification(context_for, catalogue):
    seen = 0
    for rid in ALL_RETAILERS:
        ctx = context_for(rid)
        result = evaluate_cross_sell(ctx, catalogue)
        if result.status is not CrossSellStatus.OPPORTUNITY:
            continue
        seen += 1
        history = {r.sku_id: r for r in ctx.purchase_history.records}
        assert result.evidence and all(history[e.sku_id].last_order_date == e.last_order_date for e in result.evidence)
        assert result.target_level in ("sku", "product", "brand") and result.target_name
        assert len(result.eligibility) >= 3 and result.eligibility[-1].startswith(f"{result.target_name} in the ")
        assert result.target_availability
        for a in result.target_availability:
            assert a.available_in_snapshot_units == ctx.distributor_stock.for_sku(a.sku_id).snapshot_available_units
        assert result.offer.clarification_required == (result.offer.clarify is not None)
        assert result.offer.requires_retailer_approval is True
    assert seen == 17


def test_missing_anchor_history_is_reported(context_for, catalogue):
    ctx = context_for("R011")  # trade-up tag, evidence P002
    history = set(ctx.purchase_history.sku_ids)
    replacement = next(s for s in catalogue.sku_ids if s not in history | {"P001", "P002"})
    without_anchor = with_history(ctx, "P002", sku_id=replacement)
    assert "P002" not in without_anchor.purchase_history.sku_ids
    assert evaluate_cross_sell(without_anchor, catalogue).status is CrossSellStatus.CONTRADICTED_BY_HISTORY


def test_unknown_tag_has_no_rule(context_for, catalogue):
    result = evaluate_cross_sell(with_preferences(context_for("R039"), cross_sell_tag="Mystery promo"), catalogue)
    assert result.status is CrossSellStatus.UNSUPPORTED_TAG and result.rule_id is None and result.offer is None


def test_claims_are_limited_to_recorded_history(context_for, catalogue):
    """Evidence is always in history; offers are never in history; offers are always in stock."""
    statuses = Counter()
    for rid in ALL_RETAILERS:
        ctx = context_for(rid)
        result = evaluate_cross_sell(ctx, catalogue)
        statuses[result.status] += 1
        history = set(ctx.purchase_history.sku_ids)
        assert set(result.evidence_sku_ids) <= history
        if result.offer:
            for option in result.offer.options:
                assert option.sku_id not in history and not option.retailer_has_purchase_history
                assert option.available_in_snapshot_units >= option.moq_units
                record = ctx.distributor_stock.for_sku(option.sku_id)
                assert record.snapshot_available_units == option.available_in_snapshot_units
        for sku_id in history:
            if sku_id not in result.evidence_sku_ids:
                assert f"history includes {sku_id}" not in result.reason
    assert 0 < statuses[CrossSellStatus.OPPORTUNITY] < len(ALL_RETAILERS)  # nobody is forced an offer
    assert statuses[CrossSellStatus.UNSUPPORTED_TAG] == 0


def test_rules_are_well_formed(catalogue):
    with pytest.raises(ValueError):
        type(TAG_RULES[0])(tag="x", rule_id="bad", kind="CROSS_SELL", rationale="no anchors")
    rule = type(TAG_RULES[0])
    with pytest.raises(ValueError, match="exactly two brands"):
        rule(tag="x", rule_id="bad", kind="BRAND_COMPLEMENT", complementary_brands=("Livon",), target_level="brand",
             rationale="one brand")
    with pytest.raises(ValueError, match="targets a brand"):
        rule(tag="x", rule_id="bad", kind="BRAND_COMPLEMENT", complementary_brands=("Livon", "Set Wet"),
             target_level="product", rationale="wrong level")
    unknown = rule(tag="x", rule_id="bad", kind="BRAND_COMPLEMENT", complementary_brands=("Livon", "Nope"),
                   target_level="brand", rationale="unknown brand")
    with pytest.raises(ValueError, match="unknown brand"):
        check_rules_against(catalogue, (unknown,))
    with pytest.raises(ValueError, match="duplicate"):
        rules_by_tag(TAG_RULES + TAG_RULES[:1])


# Documented in docs/business_logic.md; the counts depend only on history and the snapshot.
DOCUMENTED_OUTCOMES = {
    ("Parachute 200 ml to 500 ml trade-up", CrossSellStatus.OPPORTUNITY): 6,
    ("Parachute 200 ml to 500 ml trade-up", CrossSellStatus.ALREADY_PURCHASED): 6,
    ("Parachute 200 ml to 500 ml trade-up", CrossSellStatus.CONTRADICTED_BY_HISTORY): 11,
    ("Saffola Oats cross-sell", CrossSellStatus.OPPORTUNITY): 3,
    ("Saffola Oats cross-sell", CrossSellStatus.ALREADY_PURCHASED): 10,
    ("Livon / Set Wet personal care cross-sell", CrossSellStatus.OPPORTUNITY): 8,
    ("Livon / Set Wet personal care cross-sell", CrossSellStatus.ALREADY_PURCHASED): 9,
    ("Livon / Set Wet personal care cross-sell", CrossSellStatus.CONTRADICTED_BY_HISTORY): 2,
    ("Saffola Gold replenishment", CrossSellStatus.NOT_A_CROSS_SELL): 18,
    ("Saffola Gold replenishment", CrossSellStatus.CONTRADICTED_BY_HISTORY): 4,
    ("No clear opportunity", CrossSellStatus.NO_OPPORTUNITY_TAG): 23,
}


def test_documented_tag_outcomes(context_for, catalogue):
    outcomes = Counter()
    for rid in ALL_RETAILERS:
        result = evaluate_cross_sell(context_for(rid), catalogue)
        outcomes[(result.tag, result.status)] += 1
    assert dict(outcomes) == DOCUMENTED_OUTCOMES
