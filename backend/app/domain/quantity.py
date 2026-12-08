"""Turn a spoken or typed quantity into a number of sellable SKU units, or say why not.

The normaliser never guesses. Its input is a quantity ("10", "1 dozen",
"10 litres", "2 x 5-litre packs") plus the candidate product(s) from the SKU
resolver; its output is a structured ``QuantityResult``:

* ``RESOLVED`` - one SKU and a whole number of sellable units;
* ``AMBIGUOUS_PACKAGING`` - one product in several packs and the request does
  not say which (e.g. "10 litres of Saffola Gold": 10 x 1 litre or 2 x 5 litre);
* ``AMBIGUOUS_PRODUCT`` - candidates span several products; resolve the SKU first;
* ``UNIT_UNKNOWN`` - box / carton / case / peti or an unrecognised unit: the
  dataset has no case-pack master, so these are never converted;
* ``UNIT_CONFLICT`` - the unit contradicts the product (litres of a product sold
  by weight, a 5-litre pack of a 1-litre SKU, dozens of a non-piece SKU,
  several different units at once);
* ``INVALID_QUANTITY`` - zero, negative or fractional sellable units as stated
  ("1.5 pieces", "0", "1.1 dozen");
* ``QUANTITY_UNCLEAR`` - no usable number ("a few more than last time"), or a
  physical quantity that would be a fractional number of sellable packs
  ("1.2 litres" of a 500 ml SKU = 2.4 packs).

Physical-volume (or weight) conversion. A stated volume is converted into
sellable packs only when all of these hold:

1. the SKU is uniquely resolved (one candidate after any stated pack size);
2. the volume is explicit (a number with a measure unit);
3. the volume is exactly divisible by the pack size;
4. the result is a positive whole number of packs;
5. the units are compatible (volume for a product sold by volume, weight for
   one sold by weight).

Example: "1 litre" of Parachute Coconut Oil 500 ml (P001) = 2 packs. The rule
never chooses between SKUs: a volume against several packs of one product is
``AMBIGUOUS_PACKAGING`` even when only one pack divides it exactly. A converted
quantity (volume or dozen) sets ``retailer_confirmation_required`` so the agent
reads the pack count back before using it.

It distinguishes the physical quantity (10,000 ml) from the number of sellable
units (10 x 1-litre packs), never rounds, never reads history to infer a
quantity, and never creates a cart or confirms an order.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Literal

from pydantic import Field, computed_field, model_validator

from app.domain.base import FrozenModel
from app.domain.catalogue import pack_order
from app.domain.errors import InvalidQuantityError
from app.domain.models import Product
from app.domain.units import BaseUnit, format_measure, is_measure_unit, parse_measure_label, to_base_quantity

DOZEN = 12
PIECE_SELLING_UNIT = "piece"
SACHET_SELLING_UNIT = "sachet"

SELLABLE_UNIT_WORDS = frozenset({
    "piece", "pieces", "pc", "pcs", "nos", "unit", "units", "pack", "packs", "packet", "packets",
})
SACHET_WORDS = frozenset({"sachet", "sachets"})
DOZEN_WORDS = frozenset({"dozen", "dozens", "doz", "darjan", "darjans", "darzan"})
CONTAINER_WORDS = frozenset({
    "box", "boxes", "carton", "cartons", "case", "cases", "peti", "petis", "petiyan", "crate", "crates",
    "dabba", "dabbe", "dabbas", "bundle", "bundles", "outer", "outers", "tray", "trays",
})
_PACK_FORM_TRAILERS = SELLABLE_UNIT_WORDS | SACHET_WORDS
_NUMBER_RE = re.compile(r"^-?\d+(?:\.\d+)?$")

UnitKind = Literal["sellable", "sachet", "dozen", "measure", "container", "unknown"]


class QuantityStatus(StrEnum):
    RESOLVED = "RESOLVED"
    AMBIGUOUS_PACKAGING = "AMBIGUOUS_PACKAGING"
    AMBIGUOUS_PRODUCT = "AMBIGUOUS_PRODUCT"
    UNIT_UNKNOWN = "UNIT_UNKNOWN"
    UNIT_CONFLICT = "UNIT_CONFLICT"
    INVALID_QUANTITY = "INVALID_QUANTITY"
    QUANTITY_UNCLEAR = "QUANTITY_UNCLEAR"


class QuantityRequest(FrozenModel):
    """A quantity as stated: ``amount`` of ``unit``, optionally ``x pack_size`` packs."""

    amount: Decimal
    unit: str | None = None       # None = bare number of sellable units
    pack_size: str | None = None  # "1 litre" in "10 x 1-litre packs"


class PhysicalQuantity(FrozenModel):
    """Total product volume or weight, in whole millilitres or grams."""

    amount: int = Field(gt=0)
    unit: BaseUnit

    @computed_field  # type: ignore[prop-decorator]
    @property
    def display(self) -> str:
        return format_measure(self.amount, self.unit)


class PackagingOption(FrozenModel):
    """One way to supply an ambiguous request - for the retailer to choose, never auto-selected."""

    sku_id: str
    display_name: str
    pack_size: str
    sellable_units: int = Field(gt=0)


class QuantityResult(FrozenModel):
    """The normaliser's answer.

    ``original_text`` and ``requested`` are what the retailer said and how it
    was read (amount, unit, pack size); ``sku_id``, ``sellable_units`` and
    ``physical_quantity`` are what it resolves to; ``conversion_explanation``
    shows the arithmetic. ``retailer_confirmation_required`` is True when the
    sellable count was derived by a conversion (volume or dozen) and must be
    read back to the retailer before use - separate from the explicit order
    confirmation every order needs, which is not part of this phase.
    """

    status: QuantityStatus
    original_text: str | None = None
    requested: QuantityRequest | None = None
    candidate_sku_ids: tuple[str, ...]
    sku_id: str | None = None
    sellable_units: int | None = Field(default=None, gt=0)
    selling_unit: str | None = None
    physical_quantity: PhysicalQuantity | None = None
    options: tuple[PackagingOption, ...] = ()
    conversion_explanation: str | None = None
    retailer_confirmation_required: bool = False
    clarification_required: bool
    reason: str

    @model_validator(mode="after")
    def _consistent(self) -> QuantityResult:
        resolved = self.status is QuantityStatus.RESOLVED
        if resolved != (self.sku_id is not None and self.sellable_units is not None):
            raise ValueError("only a RESOLVED result has a SKU and a sellable quantity")
        if resolved == self.clarification_required:
            raise ValueError("every unresolved quantity requires clarification, a resolved one does not")
        if self.options and self.status is not QuantityStatus.AMBIGUOUS_PACKAGING:
            raise ValueError("packaging options belong to AMBIGUOUS_PACKAGING results only")
        if resolved and self.conversion_explanation is None:
            raise ValueError("a RESOLVED quantity explains how the sellable count was derived")
        if self.retailer_confirmation_required and not resolved:
            raise ValueError("an unresolved quantity needs clarification, not confirmation of a conversion")
        return self


class QuantityParseError(ValueError):
    """Text that cannot be read as a quantity; carries the status to report."""

    def __init__(self, status: QuantityStatus, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


def require_sellable_units(quantity: object, *, name: str = "quantity") -> int:
    """Return ``quantity`` if it is a positive whole number of sellable units, else raise."""
    if isinstance(quantity, bool) or not isinstance(quantity, int):
        raise InvalidQuantityError(f"{name} must be a whole number of sellable units, got {quantity!r}")
    if quantity < 1:
        raise InvalidQuantityError(f"{name} must be at least 1, got {quantity}")
    return quantity


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------


def classify_unit(word: str | None) -> UnitKind:
    if word is None:
        return "sellable"
    w = word.casefold()
    if w in SELLABLE_UNIT_WORDS:
        return "sellable"
    if w in SACHET_WORDS:
        return "sachet"
    if w in DOZEN_WORDS:
        return "dozen"
    if is_measure_unit(w):
        return "measure"
    if w in CONTAINER_WORDS:
        return "container"
    return "unknown"


def _quantity_tokens(text: str) -> list[str]:
    s = text.casefold().strip().replace("×", " x ").replace("*", " x ")
    s = re.sub(r"(?<=\d)\s*x\s*(?=\d)", " x ", s)       # 10x1 -> 10 x 1
    s = re.sub(r"(?<=\d)-(?=[a-z])", " ", s)             # 1-litre -> 1 litre
    s = re.sub(r"(?<=\d)(?=[a-z])|(?<=[a-z])(?=\d)", " ", s)
    s = re.sub(r"[^a-z0-9.\- ]+", " ", s)
    return s.split()


def _amount(token: str) -> Decimal:
    try:
        return Decimal(token)
    except InvalidOperation as exc:  # pragma: no cover - guarded by _NUMBER_RE
        raise QuantityParseError(QuantityStatus.QUANTITY_UNCLEAR, f"{token!r} is not a number") from exc


def parse_quantity_text(text: str) -> QuantityRequest:
    """Read the supported forms; anything else raises ``QuantityParseError``.

    Supported: ``"10"``, ``"10 pieces"``, ``"1 dozen"``, ``"2 darjan"``, ``"10 litres"``,
    ``"500 ml"``, ``"2 boxes"`` (parsed, later rejected as UNIT_UNKNOWN),
    ``"10 x 1 litre"``, ``"2 × 5-litre packs"``, ``"10 packs of 1 litre"``.
    """
    tokens = _quantity_tokens(text)
    if not any(_NUMBER_RE.match(t) for t in tokens):
        raise QuantityParseError(
            QuantityStatus.QUANTITY_UNCLEAR,
            f"{text!r} contains no number; ask the retailer for an exact quantity (never inferred from history)",
        )
    if len(tokens) == 1 and _NUMBER_RE.match(tokens[0]):
        return QuantityRequest(amount=_amount(tokens[0]))
    if len(tokens) == 2 and _NUMBER_RE.match(tokens[0]) and not _NUMBER_RE.match(tokens[1]):
        return QuantityRequest(amount=_amount(tokens[0]), unit=tokens[1])
    # "<n> x <m> <measure> [packs]"
    if (len(tokens) in (4, 5) and _NUMBER_RE.match(tokens[0]) and tokens[1] == "x"
            and _NUMBER_RE.match(tokens[2]) and is_measure_unit(tokens[3])
            and (len(tokens) == 4 or tokens[4] in _PACK_FORM_TRAILERS)):
        return QuantityRequest(amount=_amount(tokens[0]), unit="pack", pack_size=f"{tokens[2]} {tokens[3]}")
    # "<n> packs of <m> <measure>"
    if (len(tokens) == 5 and _NUMBER_RE.match(tokens[0]) and tokens[1] in _PACK_FORM_TRAILERS
            and tokens[2] == "of" and _NUMBER_RE.match(tokens[3]) and is_measure_unit(tokens[4])):
        return QuantityRequest(amount=_amount(tokens[0]), unit="pack", pack_size=f"{tokens[3]} {tokens[4]}")
    # "<n> <unit> <unit> ..." naming several different recognised units
    if _NUMBER_RE.match(tokens[0]) and len(tokens) >= 3:
        rest = tokens[1:]
        if all(classify_unit(t) != "unknown" for t in rest) and len(set(rest)) > 1:
            raise QuantityParseError(
                QuantityStatus.UNIT_CONFLICT,
                f"{text!r} names more than one unit ({', '.join(tokens[1:])}); ask which one is meant",
            )
    raise QuantityParseError(QuantityStatus.QUANTITY_UNCLEAR, f"could not read {text!r} as a quantity; ask the retailer to restate it")


# --------------------------------------------------------------------------
# Normalisation
# --------------------------------------------------------------------------


def _whole(value: Decimal) -> int | None:
    return int(value) if value == value.to_integral_value() else None


def _fmt(amount: Decimal) -> str:
    text = format(amount.normalize(), "f")
    return text


def _unresolved(status: QuantityStatus, products: Sequence[Product], reason: str, **extra: object) -> QuantityResult:
    return QuantityResult(
        status=status,
        candidate_sku_ids=tuple(sorted(p.sku_id for p in products)),
        clarification_required=True,
        reason=reason,
        **extra,  # type: ignore[arg-type]
    )


def _resolved(product: Product, units: int, explanation: str, *, converted: bool) -> QuantityResult:
    return QuantityResult(
        status=QuantityStatus.RESOLVED,
        candidate_sku_ids=(product.sku_id,),
        sku_id=product.sku_id,
        sellable_units=units,
        selling_unit=product.selling_unit,
        physical_quantity=PhysicalQuantity(amount=units * product.pack_quantity, unit=product.pack_unit),
        conversion_explanation=explanation,
        retailer_confirmation_required=converted,
        clarification_required=False,
        reason=f"{units} x {product.display_name} ({product.sku_id})"
               + ("; read the converted quantity back to the retailer for confirmation" if converted else ""),
    )


def _choose_pack(units: int, candidates: Sequence[Product], what: str, *, converted: bool) -> QuantityResult:
    """Count-based request: resolved for one pack, otherwise the retailer must pick a pack."""
    if len(candidates) == 1:
        return _resolved(candidates[0], units, what if converted else f"{what} as stated; no conversion",
                         converted=converted)
    options = tuple(PackagingOption(sku_id=p.sku_id, display_name=p.display_name, pack_size=p.pack_size,
                                    sellable_units=units) for p in candidates)
    return _unresolved(
        QuantityStatus.AMBIGUOUS_PACKAGING, candidates,
        f"{what} of {candidates[0].product_name}: which pack? "
        f"({', '.join(p.pack_size for p in candidates)})",
        options=options,
    )


def normalize_quantity(
    request: QuantityRequest | str,
    products: Sequence[Product],
    *,
    original_text: str | None = None,
) -> QuantityResult:
    """Normalise ``request`` against the candidate ``products`` from the SKU resolver.

    The result carries the original text (``request`` itself when it is a string,
    otherwise ``original_text``) and the structured request it was read as.
    """
    if not products:
        raise ValueError("normalize_quantity needs at least one candidate product")
    candidates = sorted(products, key=pack_order)
    if isinstance(request, str):
        original_text = request if original_text is None else original_text
        try:
            request = parse_quantity_text(request)
        except QuantityParseError as exc:
            result = _unresolved(exc.status, candidates, exc.reason)
            return QuantityResult(**{**dict(result), "original_text": original_text})
    result = _normalize(request, candidates)
    return QuantityResult(**{**dict(result), "original_text": original_text, "requested": request})


def _normalize(request: QuantityRequest, candidates: Sequence[Product]) -> QuantityResult:
    amount = request.amount
    if amount <= 0:
        return _unresolved(QuantityStatus.INVALID_QUANTITY, candidates,
                           f"quantity must be positive; got {_fmt(amount)}")
    names = sorted({p.product_name for p in candidates})
    if len(names) > 1:
        return _unresolved(QuantityStatus.AMBIGUOUS_PRODUCT, candidates,
                           f"the request matches several products ({', '.join(names)}); resolve the SKU first")
    product_name = names[0]

    kind = classify_unit(request.unit)
    if kind == "container":
        return _unresolved(
            QuantityStatus.UNIT_UNKNOWN, candidates,
            f"{_fmt(amount)} {request.unit}: the catalogue has no case-pack data, so the number of "
            f"{candidates[0].selling_unit}s this means is unknown; ask for the number of "
            f"{candidates[0].selling_unit}s",
        )
    if kind == "unknown":
        return _unresolved(QuantityStatus.UNIT_UNKNOWN, candidates,
                           f"{request.unit!r} is not a recognised unit; ask for the number of units")

    if request.pack_size is not None:
        pack = parse_measure_label(request.pack_size)
        if pack is None:
            return _unresolved(QuantityStatus.QUANTITY_UNCLEAR, candidates,
                               f"pack size {request.pack_size!r} is not a recognised measure")
        if kind not in ("sellable", "sachet"):
            return _unresolved(QuantityStatus.UNIT_CONFLICT, candidates,
                               f"{request.unit!r} cannot be combined with a pack size of {request.pack_size}")
        sized = [p for p in candidates if (p.pack_quantity, p.pack_unit) == pack]
        if not sized:
            return _unresolved(
                QuantityStatus.UNIT_CONFLICT, candidates,
                f"{product_name} has no {format_measure(*pack)} pack "
                f"(packs: {', '.join(p.pack_size for p in candidates)})",
            )
        candidates = sized

    if kind == "measure":
        return _from_measure(amount, request.unit or "", candidates, product_name)

    if kind == "dozen":
        not_piece = [p for p in candidates if p.selling_unit != PIECE_SELLING_UNIT]
        if not_piece:
            return _unresolved(
                QuantityStatus.UNIT_CONFLICT, candidates,
                f"a dozen means 12 pieces, but {product_name} is sold per "
                f"{' / '.join(sorted({p.selling_unit for p in not_piece}))}, not per piece; "
                f"ask for the number of units",
            )
        units = _whole(amount * DOZEN)
        if units is None:
            return _unresolved(QuantityStatus.INVALID_QUANTITY, candidates,
                               f"{_fmt(amount)} dozen is {_fmt(amount * DOZEN)} pieces, not a whole number")
        return _choose_pack(units, candidates, f"{_fmt(amount)} dozen = {units} pieces", converted=True)

    units = _whole(amount)
    if units is None:
        return _unresolved(QuantityStatus.INVALID_QUANTITY, candidates,
                           f"{_fmt(amount)} {request.unit or 'units'} is not a whole number of sellable units; "
                           f"quantities are never rounded")
    if kind == "sachet":
        wrong = [p for p in candidates if p.selling_unit != SACHET_SELLING_UNIT]
        if wrong:
            return _unresolved(QuantityStatus.UNIT_CONFLICT, candidates,
                               f"{product_name} is sold by {wrong[0].selling_unit}, not by sachet")
    what = f"{units} x {candidates[0].selling_unit}" if len(candidates) == 1 else f"{units} units"
    if request.pack_size is not None:
        what = f"{units} x {candidates[0].pack_size} packs"
    return _choose_pack(units, candidates, what, converted=False)


def _from_measure(amount: Decimal, unit: str, candidates: Sequence[Product], product_name: str) -> QuantityResult:
    base_amount, base_unit = to_base_quantity(amount, unit)
    physical = _whole(base_amount)
    if physical is None:
        return _unresolved(QuantityStatus.QUANTITY_UNCLEAR, candidates,
                           f"{_fmt(amount)} {unit} is not a whole number of {base_unit}, so it cannot be a whole "
                           f"number of packs; ask the retailer for the number of packs")
    wrong_dimension = [p for p in candidates if p.pack_unit != base_unit]
    if wrong_dimension:
        sold_by = "volume" if wrong_dimension[0].pack_unit == "ml" else "weight"
        return _unresolved(QuantityStatus.UNIT_CONFLICT, candidates,
                           f"{_fmt(amount)} {unit} cannot measure {product_name}, which is sold by {sold_by} "
                           f"({', '.join(p.pack_size for p in candidates)})")
    quantity = PhysicalQuantity(amount=physical, unit=base_unit)
    if len(candidates) > 1:
        options = tuple(
            PackagingOption(sku_id=p.sku_id, display_name=p.display_name, pack_size=p.pack_size,
                            sellable_units=physical // p.pack_quantity)
            for p in candidates if physical % p.pack_quantity == 0
        )
        ways = " or ".join(f"{o.sellable_units} x {o.pack_size} ({o.sku_id})" for o in options) or "no single pack size"
        return _unresolved(
            QuantityStatus.AMBIGUOUS_PACKAGING, candidates,
            f"{quantity.display} of {product_name} could be {ways}; ask which pack. "
            f"Mixed packs are never assumed.",
            physical_quantity=quantity, options=options,
        )
    product = candidates[0]
    stated = f"{_fmt(amount)} {unit}"
    shown = stated if unit.casefold() == base_unit else f"{stated} ({physical} {base_unit})"
    arithmetic = (f"{shown} / {product.pack_quantity} {base_unit} per pack = "
                  f"{_fmt(Decimal(physical) / product.pack_quantity)} packs of {product.display_name} "
                  f"({product.sku_id})")
    if physical % product.pack_quantity:
        return _unresolved(
            QuantityStatus.QUANTITY_UNCLEAR, candidates,
            f"{shown} is {_fmt(Decimal(physical) / product.pack_quantity)} x {product.pack_size} packs, "
            f"not a whole number of sellable packs; quantities are never rounded - ask the retailer for the "
            f"number of packs",
            physical_quantity=quantity, conversion_explanation=f"{arithmetic}: not a whole number",
        )
    units = physical // product.pack_quantity
    return _resolved(product, units, f"{arithmetic}: exact", converted=True)
