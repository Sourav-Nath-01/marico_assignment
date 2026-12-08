"""Call records of the AI agent: enums, views and the callback-time interpreter.

Pure code (no database). ``app.services.call_records`` stores these records in
the schema-v5 tables of ``schema_calls.sql``.

Callback times
--------------
A retailer asks for a callback in their own words ("after 5 PM", "kal subah",
"5 baje ke baad"). The words are always stored. :func:`interpret_callback_time`
adds a conservative reading of common English, Hindi and Hinglish forms; anything
it does not recognise stays ``NOT_INTERPRETED`` for a human to read. Nothing is
scheduled automatically: no scheduler exists in this phase.
"""

from __future__ import annotations

import re
from datetime import time
from enum import StrEnum
from typing import Literal

from pydantic import Field

from app.domain.base import FrozenModel


class CallChannel(StrEnum):
    TEXT_SIMULATION = "TEXT_SIMULATION"
    VOICE = "VOICE"


class CallOutcome(StrEnum):
    BLOCKED_DO_NOT_CALL = "BLOCKED_DO_NOT_CALL"
    DO_NOT_CALL_REQUESTED = "DO_NOT_CALL_REQUESTED"
    WRONG_PARTY = "WRONG_PARTY"
    RETAILER_UNAVAILABLE = "RETAILER_UNAVAILABLE"
    PERMISSION_DECLINED = "PERMISSION_DECLINED"
    ESCALATED = "ESCALATED"
    ORDER_CONFIRMED = "ORDER_CONFIRMED"
    CALLBACK_REQUESTED = "CALLBACK_REQUESTED"
    NO_ORDER = "NO_ORDER"
    ENDED_WITHOUT_CLOSING = "ENDED_WITHOUT_CLOSING"


class IdentityStatus(StrEnum):
    NOT_ATTEMPTED = "NOT_ATTEMPTED"
    PENDING = "PENDING"
    CONFIRMED_RETAILER = "CONFIRMED_RETAILER"
    AUTHORISED_REPRESENTATIVE = "AUTHORISED_REPRESENTATIVE"
    WRONG_PARTY = "WRONG_PARTY"
    RETAILER_UNAVAILABLE = "RETAILER_UNAVAILABLE"


VERIFIED_IDENTITIES = frozenset({IdentityStatus.CONFIRMED_RETAILER, IdentityStatus.AUTHORISED_REPRESENTATIVE})


class ConsentStatus(StrEnum):
    NOT_ASKED = "NOT_ASKED"
    GRANTED = "GRANTED"
    DECLINED = "DECLINED"


class CallbackReason(StrEnum):
    RETAILER_BUSY = "RETAILER_BUSY"
    RETAILER_UNAVAILABLE = "RETAILER_UNAVAILABLE"
    HUMAN_REQUESTED = "HUMAN_REQUESTED"
    OTHER = "OTHER"


class ComplaintCategory(StrEnum):
    WRONG_QUANTITY = "WRONG_QUANTITY"
    WRONG_PRODUCT = "WRONG_PRODUCT"
    DAMAGED_PRODUCT = "DAMAGED_PRODUCT"
    DELIVERY_DELAY = "DELIVERY_DELAY"
    PRICING_OR_BILLING = "PRICING_OR_BILLING"
    SERVICE = "SERVICE"
    OTHER = "OTHER"


class EscalationReason(StrEnum):
    HUMAN_REQUESTED = "HUMAN_REQUESTED"
    COMPLAINT = "COMPLAINT"
    COMMERCIAL_REQUEST = "COMMERCIAL_REQUEST"      # e.g. a discount the agent cannot offer
    AGENT_CANNOT_HELP = "AGENT_CANNOT_HELP"
    AGENT_SERVICE_FAILURE = "AGENT_SERVICE_FAILURE"


class InsightType(StrEnum):
    COMPETITOR_ACTIVITY = "COMPETITOR_ACTIVITY"
    RETAILER_STOCK_POSITION = "RETAILER_STOCK_POSITION"
    DEMAND_SIGNAL = "DEMAND_SIGNAL"
    OTHER = "OTHER"


class ContactStatus(FrozenModel):
    """Whether a retailer may be contacted: workbook Do_Not_Call flag OR a stored suppression."""

    retailer_id: str
    workbook_do_not_call: bool
    suppression_id: str | None = None

    @property
    def allowed(self) -> bool:
        return not self.workbook_do_not_call and self.suppression_id is None

    @property
    def sources(self) -> tuple[str, ...]:
        return tuple(name for name, active in (("workbook Do_Not_Call flag", self.workbook_do_not_call),
                                               ("do-not-call suppression", self.suppression_id is not None))
                     if active)


# --------------------------------------------------------------------------
# Callback time interpretation
# --------------------------------------------------------------------------


class CallbackInterpretation(FrozenModel):
    status: Literal["INTERPRETED", "NOT_INTERPRETED"]
    day: Literal["SAME_DAY", "NEXT_DAY"] | None = None
    earliest_local: time | None = None
    latest_local: time | None = None
    note: str = Field(min_length=1)

    def window_text(self) -> str:
        parts = []
        if self.day:
            parts.append("tomorrow" if self.day == "NEXT_DAY" else "today")
        if self.earliest_local and self.latest_local:
            parts.append(f"between {self.earliest_local:%H:%M} and {self.latest_local:%H:%M}")
        elif self.earliest_local:
            parts.append(f"from {self.earliest_local:%H:%M}")
        elif self.latest_local:
            parts.append(f"before {self.latest_local:%H:%M}")
        return " ".join(parts) or "no specific time"


_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")
_HINDI_NUMBER_WORDS = {
    "ek": 1, "do": 2, "teen": 3, "char": 4, "chaar": 4, "paanch": 5, "panch": 5, "chhe": 6, "che": 6,
    "saat": 7, "aath": 8, "nau": 9, "das": 10, "gyarah": 11, "barah": 12, "baarah": 12,
    "एक": 1, "दो": 2, "तीन": 3, "चार": 4, "पांच": 5, "पाँच": 5, "छह": 6, "सात": 7, "आठ": 8, "नौ": 9,
    "दस": 10, "ग्यारह": 11, "बारह": 12,
}
_ENGLISH_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12,
}
_PARTS_OF_DAY = {   # (earliest, latest, meridiem used for bare hours)
    "morning": (time(9), time(12), "am"), "subah": (time(9), time(12), "am"), "सुबह": (time(9), time(12), "am"),
    "afternoon": (time(12), time(16), "pm"), "dopahar": (time(12), time(16), "pm"),
    "dopehar": (time(12), time(16), "pm"), "दोपहर": (time(12), time(16), "pm"),
    "evening": (time(16), time(20), "pm"), "shaam": (time(16), time(20), "pm"), "sham": (time(16), time(20), "pm"),
    "शाम": (time(16), time(20), "pm"),
    "night": (time(19), time(21), "pm"), "raat": (time(19), time(21), "pm"), "रात": (time(19), time(21), "pm"),
}
_NEXT_DAY = ("tomorrow", "kal", "कल")
_SAME_DAY = ("today", "aaj", "आज", "tonight")
_HOUR = r"(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?"
_AFTER = re.compile(rf"\b(?:after|post|from)\s+{_HOUR}|{_HOUR}\s*(?:baje|bje|o'?clock|बजे)?\s*(?:ke\s+baad|ke\s+bad|के\s+बाद|onwards)")
_BEFORE = re.compile(rf"\bbefore\s+{_HOUR}|{_HOUR}\s*(?:baje|bje|बजे)?\s*(?:se\s+pehle|se\s+pahle|से\s+पहले)")
_BETWEEN = re.compile(rf"\bbetween\s+{_HOUR}\s+(?:and|to|-)\s+{_HOUR}|{_HOUR}\s*(?:se|to|-)\s*{_HOUR}\s*(?:baje|बजे)?\s*(?:ke\s+beech|के\s+बीच)?")
_AT = re.compile(rf"\b(?:at|around|about)\s+{_HOUR}|{_HOUR}\s*(?:baje|bje|बजे|o'?clock)|\b(\d{{1,2}})\s*(am|pm)\b")


def _normalise(text: str) -> str:
    """Casefold; Devanagari digits and number words to digits (Hindi number words only before 'baje')."""
    text = text.translate(_DEVANAGARI_DIGITS).casefold()
    text = re.sub(r"[a-z]+", lambda m: str(_ENGLISH_NUMBER_WORDS.get(m.group(0), m.group(0))), text)
    return re.sub(r"([a-z\u0900-\u097F]+)(\s*(?:baje|bje|बजे))",
                  lambda m: f"{_HINDI_NUMBER_WORDS.get(m.group(1), m.group(1))}{m.group(2)}", text)


def _clock(hour: str | None, minute: str | None, meridiem: str | None, default_meridiem: str | None) -> tuple[time, bool] | None:
    """A 24-hour time; the flag says the AM/PM was assumed (shop hours) rather than stated."""
    if hour is None:
        return None
    h, m = int(hour), int(minute or 0)
    if m > 59 or h > 23:
        return None
    assumed = False
    if meridiem:
        if h > 12:
            return None
        pm = meridiem.startswith("p")
        h = (h % 12) + (12 if pm else 0)
    elif h <= 12:
        if default_meridiem:
            pm = default_meridiem == "pm"
        else:
            pm = h <= 7 or h == 12          # shop hours: 1-7 is afternoon/evening, 8-11 morning
            assumed = h != 12
        h = (h % 12) + (12 if pm else 0)
    return time(h, m), assumed


def interpret_callback_time(text: str) -> CallbackInterpretation:
    """Read a requested callback time conservatively; unknown forms stay NOT_INTERPRETED."""
    raw = text.strip()
    if not raw:
        return CallbackInterpretation(status="NOT_INTERPRETED", note="no time was given")
    t = _normalise(raw)
    day = "NEXT_DAY" if any(re.search(rf"(?<![\w\u0900-\u097F]){w}(?![\w\u0900-\u097F])", t) for w in _NEXT_DAY) \
        else "SAME_DAY" if any(re.search(rf"(?<![\w\u0900-\u097F]){w}(?![\w\u0900-\u097F])", t) for w in _SAME_DAY) \
        else None
    part = next((v for k, v in _PARTS_OF_DAY.items()
                 if re.search(rf"(?<![\w\u0900-\u097F]){k}(?![\w\u0900-\u097F])", t)), None)
    default_meridiem = part[2] if part else None
    earliest = latest = None
    assumptions: list[str] = []

    def take(groups: tuple[str | None, ...]) -> time | None:
        result = _clock(groups[0], groups[1], groups[2], default_meridiem)
        if result is None:
            return None
        clock_time, assumed = result
        if assumed:
            stated = groups[0] + (f":{groups[1]}" if groups[1] else "")
            assumptions.append(f"{stated} read as {clock_time:%H:%M} (AM/PM not stated; shop hours assumed)")
        return clock_time

    if (m := _BETWEEN.search(t)) and any(m.groups()):
        g = m.groups()
        first, second = (g[0:3], g[3:6]) if g[0] else (g[6:9], g[9:12])
        if second[2] and not first[2]:                       # "3 to 5 pm": the first takes the second's meridiem
            first = (first[0], first[1], second[2])
        earliest, latest = take(first), take(second)
    elif (m := _AFTER.search(t)) and any(m.groups()):
        g = m.groups()
        earliest = take(g[0:3] if g[0] else g[3:6])
    elif (m := _BEFORE.search(t)) and any(m.groups()):
        g = m.groups()
        latest = take(g[0:3] if g[0] else g[3:6])
    elif (m := _AT.search(t)) and any(m.groups()):
        g = m.groups()
        if g[0]:
            at = take(g[0:3])
        elif g[3]:
            at = take(g[3:6])
        else:
            at = take((g[6], None, g[7]))
        earliest = at
    if earliest is None and latest is None and part:
        earliest, latest = part[0], part[1]
    if earliest is not None and latest is not None and earliest >= latest:
        earliest = latest = None
        assumptions.append("the times given do not form a valid window")
    if earliest is None and latest is None and day is None:
        return CallbackInterpretation(status="NOT_INTERPRETED",
                                      note=f"could not read a day or time from {raw!r}; a person must read it")
    reading = CallbackInterpretation(status="INTERPRETED", day=day, earliest_local=earliest, latest_local=latest,
                                     note="pending")
    note = f"read {raw!r} as {reading.window_text()} (retailer's local time)"
    if assumptions:
        note += "; " + "; ".join(assumptions)
    return reading.model_copy(update={"note": note})


class CallbackRecord(FrozenModel):
    callback_id: str
    retailer_id: str
    call_id: str
    reason: CallbackReason
    requested_time_text: str
    interpretation: CallbackInterpretation
    within_calling_window: bool | None
    status: Literal["PENDING_HUMAN_SCHEDULING", "CANCELLED_DO_NOT_CALL"]
    scheduled: Literal[False] = False      # no scheduler exists: a person must schedule it


class SuppressionResult(FrozenModel):
    suppression_id: str
    retailer_id: str
    created: bool                          # False: the retailer was already suppressed
    cancelled_callback_ids: tuple[str, ...] = ()
    cancelled_order_ids: tuple[str, ...] = ()


class ComplaintRecord(FrozenModel):
    complaint_id: str
    escalation_id: str
    category: ComplaintCategory


class CallSummaryView(FrozenModel):
    """Everything recorded for one call (for the demo, tests and audits). No transcript exists."""

    call_id: str
    retailer_id: str
    status: str
    outcome: str | None
    identity_status: str
    consent_status: str
    order_ids: tuple[str, ...]
    suppression_ids: tuple[str, ...]
    callback_ids: tuple[str, ...]
    complaint_ids: tuple[str, ...]
    escalation_ids: tuple[str, ...]
    insight_ids: tuple[str, ...]
