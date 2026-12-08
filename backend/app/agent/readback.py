"""Localized canonical order read-back (deterministic templates; no model involved).

The read-back is rendered only from the order engine's structured
:class:`~app.domain.orders.ReadbackSummary`. Every commercial value - product and
pack size (catalogue text, never translated), SKU ID, quantity, selling unit,
billing price per unit, line total and order total - is copied from that summary
as digits; nothing is recalculated, rounded or translated by a model. The backend
speaks this text itself (see ``CallAgent``), so the retailer hears the complete
order in the call language before being asked to confirm it.

Reviewed templates exist for English, Hindi (Devanagari) and Hinglish (romanised
Hindi). Any other language is **explicitly unsupported**:
:func:`render_readback` raises :class:`UnsupportedReadbackLanguage` instead of
substituting another language, and the read-back tool asks the model to agree a
supported language with the retailer first (or to arrange a person who speaks
theirs).
"""

from __future__ import annotations

import re

from app.domain.orders import ReadbackLine, ReadbackSummary

READBACK_LANGUAGES = ("English", "Hindi", "Hinglish")


class UnsupportedReadbackLanguage(ValueError):
    """No reviewed read-back template exists for this language."""

    def __init__(self, language: str) -> None:
        super().__init__(f"no reviewed read-back template for {language!r}; supported: "
                         f"{', '.join(READBACK_LANGUAGES)}")
        self.language = language


# The question that ends every read-back, and the follow-up asked when an answer is
# not an explicit confirmation. Both name the exact words that confirm.
CONFIRMATION_QUESTION = {
    "English": 'Do you confirm this order? To place it, please say "Yes, confirm".',
    "Hindi": 'क्या आप यह ऑर्डर कन्फर्म करते हैं? ऑर्डर देने के लिए कृपया "हाँ, कन्फर्म" कहिए।',
    "Hinglish": 'Kya aap yeh order confirm karte hain? Order place karne ke liye "Haan, confirm" boliye.',
}
CONFIRMATION_FOLLOW_UP = {
    "English": 'The order is not placed yet. If you want me to place it, please say "Yes, confirm". '
               "If something should change, tell me what to change.",
    "Hindi": 'ऑर्डर अभी दर्ज नहीं हुआ है। अगर आप इसे देना चाहते हैं, तो कृपया "हाँ, कन्फर्म" कहिए। '
             "कुछ बदलना हो तो बताइए।",
    "Hinglish": 'Order abhi place nahi hua hai. Agar aap ise dena chahte hain, to "Haan, confirm" boliye. '
                "Kuch badalna ho to bataiye.",
}

_LITRE_PACK = re.compile(r"^(\d+)-litre pack$")


def _unit(unit: str, quantity: int, language: str) -> str:
    """The catalogue selling unit in ``language`` (catalogue text verbatim if no translation is known)."""
    litre = _LITRE_PACK.match(unit)
    if language == "English":
        return unit if quantity == 1 else f"{unit}s"
    if language == "Hindi":
        if litre:
            return f"{litre.group(1)}-लीटर पैक"
        return {"piece": "पीस", "sachet": "सैशे"}.get(unit, unit)
    return unit    # Hinglish keeps the catalogue word, unchanged in the plural ("20 piece", "5 1-litre pack")


def _line(n: int, line: ReadbackLine, language: str) -> str:
    product = f"{line.product_name} {line.pack_size} ({line.sku_id})"
    qty, price, total = line.quantity_units, line.unit_billing_price_inr, line.line_total_inr
    if language == "English":
        return f"{n}. {product}: {qty} {_unit(line.selling_unit, qty, language)} at INR {price} each = INR {total}"
    one = _unit(line.selling_unit, 1, language)
    if language == "Hindi":
        return f"{n}. {product}: {qty} {_unit(line.selling_unit, qty, language)}, ₹{price} प्रति {one} = ₹{total}"
    return f"{n}. {product}: {qty} {_unit(line.selling_unit, qty, language)}, ₹{price} per {one} = ₹{total}"


def render_readback(summary: ReadbackSummary, language: str) -> str:
    """The complete read-back in ``language``, ending with the confirmation question."""
    if language not in READBACK_LANGUAGES:
        raise UnsupportedReadbackLanguage(language)
    s = summary
    snapshot = s.stock_snapshot_date.isoformat()
    lines = [_line(n, line, language) for n, line in enumerate(s.lines, start=1)]
    if language == "English":
        head = (f"Order {s.order_id} for {s.retailer_name} ({s.retailer_id}), supplied by your distributor "
                f"{s.distributor_id}:")
        tail = [f"Total: INR {s.total_value_inr} at the distributor billing price. No discounts, taxes, schemes "
                f"or delivery charges are included.",
                f"Stock was checked against the distributor's inventory snapshot of {snapshot} and is reserved "
                f"only when you confirm."]
    elif language == "Hindi":
        head = (f"ऑर्डर {s.order_id}, {s.retailer_name} ({s.retailer_id}) के लिए, आपके डिस्ट्रीब्यूटर "
                f"{s.distributor_id} से:")
        tail = [f"कुल: ₹{s.total_value_inr}, डिस्ट्रीब्यूटर बिलिंग प्राइस पर। इसमें कोई छूट, टैक्स, स्कीम या "
                f"डिलीवरी चार्ज शामिल नहीं है।",
                f"स्टॉक {snapshot} के डिस्ट्रीब्यूटर इन्वेंटरी स्नैपशॉट से जाँचा गया है; यह आपके कन्फर्म करने "
                f"पर ही रिज़र्व होगा।"]
    else:
        head = (f"Order {s.order_id}, {s.retailer_name} ({s.retailer_id}) ke liye, aapke distributor "
                f"{s.distributor_id} se:")
        tail = [f"Total: ₹{s.total_value_inr}, distributor billing price par. Isme koi discount, tax, scheme ya "
                f"delivery charge shamil nahi hai.",
                f"Stock {snapshot} ke distributor inventory snapshot se check kiya gaya hai; yeh aapke confirm "
                f"karne par hi reserve hoga."]
    return "\n".join([head, *lines, *tail, CONFIRMATION_QUESTION[language]])


def follow_up_question(language: str) -> str:
    """The explicit confirmation follow-up in ``language`` (only for supported read-back languages)."""
    if language not in READBACK_LANGUAGES:
        raise UnsupportedReadbackLanguage(language)
    return CONFIRMATION_FOLLOW_UP[language]
