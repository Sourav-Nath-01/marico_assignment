"""Cross-sell validation: the dataset's tags are hints, checked against purchase history.

Every ``Cross_Sell_Tag`` value maps to one explicit rule in ``TAG_RULES``. A
tag only produces an offer when all of these hold:

1. the tag has a cross-sell, trade-up or brand-complement rule (not a
   replenishment tag and not "No clear opportunity");
2. the retailer's purchase history contains the rule's evidence;
3. the target is *not* already in the retailer's history (never pitch
   something they already buy as "new");
4. at least one target SKU is in stock (at least its MOQ) at the retailer's
   mapped distributor's snapshot.

Targets are never chosen by an arbitrary priority. An offer names its target
(a SKU, a product or a brand) and lists *every* offerable SKU of that target;
when there is more than one, the offer requires retailer clarification instead
of picking one. The listing order (SKU ID) is presentation only.

Every assessment exposes the evidence (history records), the target, why it is
or is not eligible, the target's snapshot availability and any remaining
clarification. Replenishment of a product already bought is never presented as
a cross-sell. Statements are limited to what the history shows; the history is
a 10-SKU summary, so the absence of a SKU means "no recorded purchase", not
proof that the retailer never stocks it.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from enum import StrEnum
from typing import Literal

from pydantic import Field, computed_field, model_validator

from app.domain.alternatives import PackOption, in_stock_option
from app.domain.base import FrozenModel
from app.domain.catalogue import Catalogue
from app.domain.context import RetailerContext
from app.domain.errors import InventoryRecordMissingError
from app.domain.models import Product, PurchaseHistoryRecord

HISTORY_SCOPE_CAVEAT = (
    "Purchase history covers 10 SKUs per retailer; a SKU missing from it has no recorded "
    "purchase, which is not proof that the retailer never stocks it."
)


class TagKind(StrEnum):
    CROSS_SELL = "CROSS_SELL"
    TRADE_UP = "TRADE_UP"
    BRAND_COMPLEMENT = "BRAND_COMPLEMENT"
    REPLENISHMENT_HINT = "REPLENISHMENT_HINT"
    NO_OPPORTUNITY = "NO_OPPORTUNITY"


class CrossSellStatus(StrEnum):
    OPPORTUNITY = "OPPORTUNITY"
    NO_OPPORTUNITY_TAG = "NO_OPPORTUNITY_TAG"
    NOT_A_CROSS_SELL = "NOT_A_CROSS_SELL"
    CONTRADICTED_BY_HISTORY = "CONTRADICTED_BY_HISTORY"
    ALREADY_PURCHASED = "ALREADY_PURCHASED"
    TARGET_UNAVAILABLE = "TARGET_UNAVAILABLE"
    UNSUPPORTED_TAG = "UNSUPPORTED_TAG"


TargetLevel = Literal["sku", "product", "brand"]


class TagRule(FrozenModel):
    """How one dataset tag is interpreted and validated.

    * ``CROSS_SELL`` / ``TRADE_UP``: evidence = any ``anchor_sku_ids`` in history;
      target = ``target_sku_ids`` (one SKU or one product, never a priority list).
    * ``BRAND_COMPLEMENT``: evidence = history in exactly one of the two
      ``complementary_brands``; target = the other brand.
    * ``REPLENISHMENT_HINT``: ``anchor_sku_ids`` name what the tag refers to; no target.
    """

    tag: str
    rule_id: str
    kind: TagKind
    anchor_sku_ids: tuple[str, ...] = ()
    target_sku_ids: tuple[str, ...] = ()
    target_level: TargetLevel | None = None
    already_purchased_means: Literal["same_sku", "same_product"] = "same_product"
    complementary_brands: tuple[str, ...] = ()
    rationale: str

    @model_validator(mode="after")
    def _shape(self) -> TagRule:
        if self.kind in (TagKind.CROSS_SELL, TagKind.TRADE_UP):
            if not (self.anchor_sku_ids and self.target_sku_ids and self.target_level in ("sku", "product")):
                raise ValueError(f"{self.rule_id}: needs anchor SKUs, target SKUs and a sku/product target level")
            if self.target_level == "sku" and len(self.target_sku_ids) != 1:
                raise ValueError(f"{self.rule_id}: a SKU-level target names exactly one SKU")
        elif self.kind is TagKind.BRAND_COMPLEMENT:
            if len(set(self.complementary_brands)) != 2 or self.anchor_sku_ids or self.target_sku_ids:
                raise ValueError(f"{self.rule_id}: a brand complement names exactly two brands and no SKUs")
            if self.target_level != "brand":
                raise ValueError(f"{self.rule_id}: a brand complement targets a brand")
        else:
            if self.target_sku_ids or self.complementary_brands or self.target_level:
                raise ValueError(f"{self.rule_id}: only offering rules have targets")
            if self.kind is TagKind.REPLENISHMENT_HINT and not self.anchor_sku_ids:
                raise ValueError(f"{self.rule_id}: a replenishment hint must name the SKUs it refers to")
        return self


TAG_RULES: tuple[TagRule, ...] = (
    TagRule(
        tag="Parachute 200 ml to 500 ml trade-up",
        rule_id="XS-PARACHUTE-TRADE-UP",
        kind=TagKind.TRADE_UP,
        anchor_sku_ids=("P002",),
        target_sku_ids=("P001",),
        target_level="sku",
        already_purchased_means="same_sku",
        rationale=(
            "The retailer buys Parachute Coconut Oil 200 ml (P002); the same oil in 500 ml (P001) is a larger "
            "pack of a product already on their shelf. Parachute Advansed 200 ml variants (P004, P005) have no "
            "500 ml pack, so they are not evidence for this trade-up."
        ),
    ),
    TagRule(
        tag="Saffola Oats cross-sell",
        rule_id="XS-SAFFOLA-OATS",
        kind=TagKind.CROSS_SELL,
        anchor_sku_ids=("P006", "P007", "P008", "P011", "P019", "P020"),
        target_sku_ids=("P009", "P010"),
        target_level="product",
        rationale=(
            "The retailer already buys other Saffola products (edible oils, Masala Oats, honey or peanut "
            "butter); Saffola Oats extends the same brand on their shelf."
        ),
    ),
    TagRule(
        tag="Livon / Set Wet personal care cross-sell",
        rule_id="XS-LIVON-SET-WET",
        kind=TagKind.BRAND_COMPLEMENT,
        complementary_brands=("Livon", "Set Wet"),
        target_level="brand",
        rationale=(
            "The retailer buys one of the two brands named by the tag and has no record of the other. "
            "Purchases of other personal-care products are not evidence for this rule."
        ),
    ),
    TagRule(
        tag="Saffola Gold replenishment",
        rule_id="TAG-SAFFOLA-GOLD-REPLENISHMENT",
        kind=TagKind.REPLENISHMENT_HINT,
        anchor_sku_ids=("P006", "P007"),
        rationale=(
            "Replenishing a product the retailer already buys is not a cross-sell. Saffola Gold is ranked by "
            "the replenishment engine like every other usual SKU; the tag does not boost it."
        ),
    ),
    TagRule(
        tag="No clear opportunity",
        rule_id="TAG-NO-OPPORTUNITY",
        kind=TagKind.NO_OPPORTUNITY,
        rationale="The dataset records no cross-sell opportunity for this retailer; none is invented.",
    ),
)


# --------------------------------------------------------------------------
# Result models
# --------------------------------------------------------------------------


class EvidenceItem(FrozenModel):
    """A purchase-history record used as evidence (historical, not shelf stock)."""

    sku_id: str
    display_name: str
    brand: str
    last_order_date: date
    average_monthly_quantity_units: int = Field(ge=0)


class TargetAvailability(FrozenModel):
    """Snapshot stock of one target SKU at the mapped distributor."""

    sku_id: str
    display_name: str
    available_in_snapshot_units: int = Field(ge=0)
    moq_units: int = Field(ge=1)
    offerable: bool  # snapshot units cover the MOQ


class CrossSellOffer(FrozenModel):
    """What may be mentioned - a suggestion the retailer may decline, never an order."""

    target_level: TargetLevel
    target_name: str
    options: tuple[PackOption, ...] = Field(min_length=1)  # every offerable SKU, in SKU ID order
    clarification_required: bool
    clarify: Literal["product", "pack_size"] | None = None
    requires_retailer_approval: Literal[True] = True

    @model_validator(mode="after")
    def _clarification(self) -> CrossSellOffer:
        if self.clarification_required != (len(self.options) > 1):
            raise ValueError("clarification is required exactly when more than one SKU could be offered")
        if self.clarification_required != (self.clarify is not None):
            raise ValueError("clarify must say what to ask when clarification is required")
        return self


class CrossSellAssessment(FrozenModel):
    retailer_id: str
    tag: str
    rule_id: str | None
    kind: TagKind | None
    status: CrossSellStatus
    evidence: tuple[EvidenceItem, ...] = ()
    target_level: TargetLevel | None = None
    target_name: str | None = None
    target_availability: tuple[TargetAvailability, ...] = ()
    eligibility: tuple[str, ...] = ()  # the conditions that made it an opportunity
    offer: CrossSellOffer | None = None
    reason: str
    history_caveat: str = HISTORY_SCOPE_CAVEAT

    @computed_field  # type: ignore[prop-decorator]
    @property
    def evidence_sku_ids(self) -> tuple[str, ...]:
        return tuple(e.sku_id for e in self.evidence)

    @model_validator(mode="after")
    def _consistent(self) -> CrossSellAssessment:
        opportunity = self.status is CrossSellStatus.OPPORTUNITY
        if (self.offer is not None) != opportunity:
            raise ValueError("an offer exists exactly when the status is OPPORTUNITY")
        if opportunity and not (self.evidence and self.eligibility and self.target_availability):
            raise ValueError("an opportunity must expose evidence, eligibility and availability")
        if self.offer and (self.offer.target_name, self.offer.target_level) != (self.target_name, self.target_level):
            raise ValueError("the offer must match the assessment's target")
        return self


# --------------------------------------------------------------------------
# Evaluation
# --------------------------------------------------------------------------


def rules_by_tag(rules: tuple[TagRule, ...] = TAG_RULES) -> dict[str, TagRule]:
    mapping: dict[str, TagRule] = {}
    for rule in rules:
        if rule.tag in mapping:
            raise ValueError(f"duplicate rule for tag {rule.tag!r}")
        mapping[rule.tag] = rule
    return mapping


def check_rules_against(catalogue: Catalogue, rules: tuple[TagRule, ...] = TAG_RULES) -> None:
    """Every SKU and brand a rule names must exist in the catalogue."""
    brands = {p.brand for p in catalogue.products}
    for rule in rules:
        catalogue.select((*rule.anchor_sku_ids, *rule.target_sku_ids))
        unknown = sorted(set(rule.complementary_brands) - brands)
        if unknown:
            raise ValueError(f"{rule.rule_id}: unknown brand(s) {unknown}")


def _names(catalogue: Catalogue, sku_ids: Iterable[str]) -> str:
    return ", ".join(f"{s} {catalogue.require(s).display_name}" for s in sku_ids)


def _evidence(records: Iterable[PurchaseHistoryRecord], catalogue: Catalogue) -> tuple[EvidenceItem, ...]:
    items = []
    for record in sorted(records, key=lambda r: r.sku_id):
        product = catalogue.require(record.sku_id)
        items.append(EvidenceItem(sku_id=record.sku_id, display_name=product.display_name, brand=product.brand,
                                  last_order_date=record.last_order_date,
                                  average_monthly_quantity_units=record.average_monthly_quantity_units))
    return tuple(items)


def _availability(context: RetailerContext, product: Product) -> TargetAvailability:
    record = context.distributor_stock.for_sku(product.sku_id)
    if record is None:
        raise InventoryRecordMissingError(f"distributor {context.distributor_id} has no record for {product.sku_id}")
    return TargetAvailability(sku_id=product.sku_id, display_name=product.display_name,
                              available_in_snapshot_units=record.snapshot_available_units, moq_units=product.moq_units,
                              offerable=record.snapshot_available_units >= product.moq_units)


def _offer_or_unavailable(
    base: dict[str, object],
    context: RetailerContext,
    rule: TagRule,
    evidence: tuple[EvidenceItem, ...],
    target_level: TargetLevel,
    target_name: str,
    targets: tuple[Product, ...],
    eligibility: list[str],
) -> CrossSellAssessment:
    """Check the target's stock; offer every offerable SKU, or report it unavailable."""
    targets = tuple(sorted(targets, key=lambda p: p.sku_id))
    availability = tuple(_availability(context, p) for p in targets)
    stock_text = ", ".join(f"{a.sku_id} {a.display_name}: {a.available_in_snapshot_units}" for a in availability)
    snapshot = f"{context.distributor_id} snapshot of {context.snapshot_date.isoformat()}"
    target = {"target_level": target_level, "target_name": target_name, "target_availability": availability}
    purchased = set(context.purchase_history.sku_ids)
    options = tuple(o for p in targets if (o := in_stock_option(p, context.distributor_stock, purchased)) is not None)
    if not options:
        return CrossSellAssessment(
            **base, **target, status=CrossSellStatus.TARGET_UNAVAILABLE, evidence=evidence,  # type: ignore[arg-type]
            reason=f"{target_name} is not in stock (at least MOQ) in the {snapshot} ({stock_text}); nothing is offered",
        )
    clarify: Literal["product", "pack_size"] | None = None
    if len(options) > 1:
        offered = {o.sku_id for o in options}
        offered_products = {p.product_name for p in targets if p.sku_id in offered}
        clarify = "pack_size" if len(offered_products) == 1 else "product"
    offer = CrossSellOffer(target_level=target_level, target_name=target_name, options=options,
                           clarification_required=len(options) > 1, clarify=clarify)
    eligibility = [*eligibility, f"{target_name} in the {snapshot}: {stock_text}"]
    ask = (f" Several SKUs qualify, so ask the retailer which {'pack size' if clarify == 'pack_size' else 'product'}; "
           f"none is chosen for them." if clarify else "")
    return CrossSellAssessment(
        **base, **target, status=CrossSellStatus.OPPORTUNITY, evidence=evidence,  # type: ignore[arg-type]
        eligibility=tuple(eligibility), offer=offer,
        reason=f"{'; '.join(eligibility)}. {rule.rationale}{ask} Mention once; the retailer may decline.",
    )


def _evaluate_brand_complement(
    base: dict[str, object], context: RetailerContext, catalogue: Catalogue, rule: TagRule
) -> CrossSellAssessment:
    first, second = rule.complementary_brands
    history = context.purchase_history.records
    by_brand = {b: [r for r in history if catalogue.require(r.sku_id).brand == b] for b in (first, second)}
    if by_brand[first] and by_brand[second]:
        evidence = _evidence([*by_brand[first], *by_brand[second]], catalogue)
        return CrossSellAssessment(
            **base, status=CrossSellStatus.ALREADY_PURCHASED, evidence=evidence,  # type: ignore[arg-type]
            reason=(f"history already includes both {first} and {second} "
                    f"({_names(catalogue, (e.sku_id for e in evidence))}); no new cross-sell is generated"),
        )
    if not by_brand[first] and not by_brand[second]:
        unrelated = sorted(r.sku_id for r in history if catalogue.require(r.sku_id).category == "Personal care")
        ignored = (f"; other personal-care purchases ({_names(catalogue, unrelated)}) are not evidence for this rule"
                   if unrelated else "")
        return CrossSellAssessment(
            **base, status=CrossSellStatus.CONTRADICTED_BY_HISTORY,  # type: ignore[arg-type]
            reason=f"tag {rule.tag!r} is not supported: history has no {first} or {second} purchase{ignored}; "
                   f"no cross-sell is generated",
        )
    have, missing = (first, second) if by_brand[first] else (second, first)
    evidence = _evidence(by_brand[have], catalogue)
    eligibility = [
        f"history includes {have}: {_names(catalogue, (e.sku_id for e in evidence))}",
        f"history has no record of {missing}",
    ]
    targets = tuple(p for p in catalogue.products if p.brand == missing)
    return _offer_or_unavailable(base, context, rule, evidence, "brand", missing, targets, eligibility)


def evaluate_cross_sell(
    context: RetailerContext,
    catalogue: Catalogue,
    rules: tuple[TagRule, ...] = TAG_RULES,
) -> CrossSellAssessment:
    """Validate the retailer's cross-sell tag against its history and the mapped distributor's stock."""
    tag = context.preferences.cross_sell_tag
    rule = rules_by_tag(rules).get(tag)
    base: dict[str, object] = {"retailer_id": context.retailer_id, "tag": tag}
    if rule is None:
        return CrossSellAssessment(**base, rule_id=None, kind=None, status=CrossSellStatus.UNSUPPORTED_TAG,  # type: ignore[arg-type]
                                   reason=f"no validation rule exists for tag {tag!r}; no cross-sell is generated")
    base |= {"rule_id": rule.rule_id, "kind": rule.kind}

    if rule.kind is TagKind.NO_OPPORTUNITY:
        return CrossSellAssessment(**base, status=CrossSellStatus.NO_OPPORTUNITY_TAG, reason=rule.rationale)  # type: ignore[arg-type]
    if rule.kind is TagKind.BRAND_COMPLEMENT:
        return _evaluate_brand_complement(base, context, catalogue, rule)

    history = {r.sku_id: r for r in context.purchase_history.records}
    evidence = _evidence((history[s] for s in rule.anchor_sku_ids if s in history), catalogue)
    if not evidence:
        return CrossSellAssessment(
            **base, status=CrossSellStatus.CONTRADICTED_BY_HISTORY,  # type: ignore[arg-type]
            reason=(f"tag {tag!r} is not supported: the purchase history has no record of "
                    f"{_names(catalogue, rule.anchor_sku_ids)}; no cross-sell is generated"),
        )
    evidence_names = _names(catalogue, (e.sku_id for e in evidence))

    if rule.kind is TagKind.REPLENISHMENT_HINT:
        return CrossSellAssessment(
            **base, status=CrossSellStatus.NOT_A_CROSS_SELL, evidence=evidence,  # type: ignore[arg-type]
            reason=(f"history includes {evidence_names}, so the tag describes replenishment, which "
                    f"the replenishment ranking already covers. {rule.rationale}"),
        )

    targets = catalogue.select(rule.target_sku_ids)
    purchased_products = {catalogue.require(s).product_name for s in history}
    if rule.already_purchased_means == "same_sku":
        new = tuple(p for p in targets if p.sku_id not in history)
    else:
        new = tuple(p for p in targets if p.product_name not in purchased_products)
    assert rule.target_level in ("sku", "product")
    target_name = targets[0].display_name if rule.target_level == "sku" else targets[0].product_name
    if not new:
        return CrossSellAssessment(
            **base, status=CrossSellStatus.ALREADY_PURCHASED, evidence=evidence,  # type: ignore[arg-type]
            target_level=rule.target_level, target_name=target_name,
            reason=(f"history already includes the target {target_name} "
                    f"({_names(catalogue, (s for s in rule.target_sku_ids if s in history))}); "
                    f"it is not offered as a new cross-sell"),
        )
    eligibility = [f"history includes {evidence_names}", f"history has no record of {target_name}"]
    return _offer_or_unavailable(base, context, rule, evidence, rule.target_level, target_name, new, eligibility)
