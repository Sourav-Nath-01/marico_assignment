"""Physical measure units shared by the SKU resolver and the quantity normaliser.

Catalogue pack sizes are normalised to whole millilitres or grams
(``app.domain.models.parse_pack_size``). Requests use many spellings
("ltr", "1L", "kilo"), so every accepted spelling maps to the same two base
units here. Volume and mass are never converted into each other, and nothing
here knows about boxes, cartons or cases: the dataset has no case-pack master.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Literal

BaseUnit = Literal["ml", "g"]

MEASURE_UNITS: dict[str, tuple[BaseUnit, int]] = {
    **dict.fromkeys(("ml", "mls", "millilitre", "millilitres", "milliliter", "milliliters"), ("ml", 1)),
    **dict.fromkeys(("l", "lt", "ltr", "ltrs", "litre", "litres", "liter", "liters"), ("ml", 1000)),
    **dict.fromkeys(("g", "gm", "gms", "gram", "grams", "gramme", "grammes"), ("g", 1)),
    **dict.fromkeys(("kg", "kgs", "kilo", "kilos", "kilogram", "kilograms"), ("g", 1000)),
}

_MEASURE_LABEL_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*-?\s*([a-z]+)\s*$")


def is_measure_unit(word: str) -> bool:
    return word.casefold() in MEASURE_UNITS


def to_base_quantity(amount: Decimal, unit_word: str) -> tuple[Decimal, BaseUnit]:
    """Exact conversion of ``amount unit_word`` to millilitres or grams.

    Raises ``KeyError`` for a word that is not a measure unit.
    """
    base_unit, factor = MEASURE_UNITS[unit_word.casefold()]
    return amount * factor, base_unit


def parse_measure_label(label: str) -> tuple[int, BaseUnit] | None:
    """``"1 litre"`` / ``"1L"`` / ``"1-ltr"`` / ``"1000 ml"`` -> ``(1000, "ml")``.

    Returns ``None`` for anything that is not a single positive whole amount of
    a known measure unit, so callers can report it instead of guessing.
    """
    match = _MEASURE_LABEL_RE.match(label.casefold())
    if not match or match.group(2) not in MEASURE_UNITS:
        return None
    try:
        quantity, base_unit = to_base_quantity(Decimal(match.group(1)), match.group(2))
    except InvalidOperation:
        return None
    if quantity <= 0 or quantity != quantity.to_integral_value():
        return None
    return int(quantity), base_unit


def format_measure(quantity: int, unit: BaseUnit) -> str:
    """``10000, "ml"`` -> ``"10 litre"``; ``500, "ml"`` -> ``"500 ml"``; ``1000, "g"`` -> ``"1 kg"``."""
    if quantity % 1000 == 0:
        return f"{quantity // 1000} {'litre' if unit == 'ml' else 'kg'}"
    return f"{quantity} {unit}"
