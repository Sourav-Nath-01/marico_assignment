"""Contract between the future multilingual language layer and the quantity validator.

No language layer exists in this phase, and no LLM or paid API is used. This
module fixes the interface the future layer (Phase 3+) must provide, and the
backend validation its output goes through.

What the language layer provides - a ``ProposedQuantity``:

* ``original_expression`` - the retailer's words, verbatim ("do darjan",
  "dhai litre", "ek peti"), kept for read-back and audit;
* one canonical reading: a numeric ``amount`` and a ``unit`` from
  ``CANONICAL_UNITS`` (``None`` for a bare number), plus a ``pack_size`` when
  one was stated ("2 x 5 litre" -> amount 2, unit "unit", pack_size "5 litre");
* ``confidence`` in that reading (0..1);
* ``unresolved_reason`` instead of a reading when it cannot propose one.

What the language layer cannot do: it cannot validate stock, choose a SKU or a
pack, round a quantity, or confirm an order. ``ProposedQuantity`` has no field
for any of these and rejects unknown fields, so such a claim cannot be passed in.

What the backend validates - ``validate_proposed_quantity``:

1. an unresolved or amount-less proposal -> ``QUANTITY_UNCLEAR``;
2. confidence below ``MIN_QUANTITY_CONFIDENCE`` -> ``QUANTITY_UNCLEAR``: the
   agent asks the retailer to confirm or restate; the low-confidence reading is
   kept in ``requested`` for the question, never used;
3. otherwise the canonical reading goes through ``normalize_quantity``, which
   checks whole positive quantities, unit compatibility, exact pack
   conversion and product / packaging ambiguity, exactly as for typed input.

The original expression is preserved in every result (``original_text``).

Confidence threshold. ``MIN_QUANTITY_CONFIDENCE`` (0.85) is a provisional
interpretation threshold: below it, the reading is not used and the retailer
is asked. It is not a calibrated probability that the reading is correct; the
language layer's scores have not been measured against real calls, and the
value must be tuned on labelled transcripts before it is relied on. A score
at or above it only lets the reading reach validation. It never relaxes any
rule. Regardless of confidence:

* an ambiguous product or pack unit requires clarification
  (``AMBIGUOUS_PRODUCT`` / ``AMBIGUOUS_PACKAGING``);
* a box / carton / case / crate quantity requires clarification
  (``UNIT_UNKNOWN``: there is no case-pack data to convert it);
* an invalid quantity (zero, negative, fractional sellable units, a fractional
  pack) is rejected (``INVALID_QUANTITY`` / ``QUANTITY_UNCLEAR``);
* stock is always validated independently against the mapped distributor's
  snapshot (``app.domain.inventory``); a quantity result says nothing about stock;
* the LLM never confirms an order. Neither ``ProposedQuantity`` nor
  ``QuantityResult`` can carry an order confirmation; orders and their
  explicit confirmation by the retailer are not part of this phase.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import Literal, get_args

from pydantic import Field

from app.domain.base import FrozenModel
from app.domain.catalogue import pack_order
from app.domain.models import Product
from app.domain.quantity import QuantityRequest, QuantityResult, QuantityStatus, normalize_quantity

# Provisional interpretation threshold, not a calibrated probability of correctness (see above).
MIN_QUANTITY_CONFIDENCE = 0.85

# The canonical vocabulary the language layer maps spoken units onto
# ("darjan" -> "dozen", "packet" / "piece" / "nos" -> "unit", "peti" -> "case").
CanonicalUnit = Literal["unit", "sachet", "dozen", "ml", "litre", "g", "kg", "box", "carton", "case", "crate"]
CANONICAL_UNITS: tuple[str, ...] = get_args(CanonicalUnit)


class ProposedQuantity(FrozenModel):
    """One canonical reading of a spoken quantity, proposed by the language layer (untrusted input)."""

    original_expression: str = Field(min_length=1)
    language: str | None = None             # e.g. "hi", "en", "hi-Latn"; informational only
    amount: Decimal | None = None
    unit: CanonicalUnit | None = None       # None = a bare number of sellable units
    pack_size: str | None = None            # canonical measure label, e.g. "5 litre", "500 ml"
    confidence: float = Field(ge=0, le=1)
    unresolved_reason: str | None = None    # set when the layer cannot propose a reading


def _reading(proposal: ProposedQuantity) -> str:
    parts = [format(proposal.amount.normalize(), "f") if proposal.amount is not None else "?"]
    if proposal.unit:
        parts.append(proposal.unit)
    if proposal.pack_size:
        parts.append(f"x {proposal.pack_size}")
    return " ".join(parts)


def _unclear(proposal: ProposedQuantity, products: Sequence[Product], reason: str,
             requested: QuantityRequest | None = None) -> QuantityResult:
    return QuantityResult(
        status=QuantityStatus.QUANTITY_UNCLEAR,
        original_text=proposal.original_expression,
        requested=requested,
        candidate_sku_ids=tuple(sorted(p.sku_id for p in products)),
        clarification_required=True,
        reason=reason,
    )


def validate_proposed_quantity(
    proposal: ProposedQuantity,
    products: Sequence[Product],
    *,
    min_confidence: float = MIN_QUANTITY_CONFIDENCE,
) -> QuantityResult:
    """Validate the language layer's reading against the candidate ``products`` from the SKU resolver."""
    if not products:
        raise ValueError("validate_proposed_quantity needs at least one candidate product")
    if not 0 < min_confidence <= 1:
        raise ValueError(f"min_confidence must be in (0, 1], got {min_confidence}")
    candidates = sorted(products, key=pack_order)
    expression = proposal.original_expression

    if proposal.unresolved_reason is not None:
        return _unclear(proposal, candidates,
                        f"the language layer could not read {expression!r} as a quantity "
                        f"({proposal.unresolved_reason}); ask the retailer to restate it")
    if proposal.amount is None:
        return _unclear(proposal, candidates,
                        f"no amount was proposed for {expression!r}; ask the retailer for the exact quantity")

    request = QuantityRequest(amount=proposal.amount, unit=proposal.unit, pack_size=proposal.pack_size)
    if proposal.confidence < min_confidence:
        return _unclear(proposal, candidates,
                        f"low confidence ({proposal.confidence:.2f} < {min_confidence:.2f}) in reading "
                        f"{expression!r} as {_reading(proposal)}; confirm or restate the quantity with the "
                        f"retailer before using it", requested=request)
    return normalize_quantity(request, candidates, original_text=expression)
