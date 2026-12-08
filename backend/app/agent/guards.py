"""Deterministic guards around the LLM.

Input side
    * :func:`sanitise_utterance` - retailer text is data: it is length-capped, control
      characters are removed and angle brackets are neutralised so it cannot forge
      the ``<operator_note>`` / ``<call_state>`` markup the backend uses.
    * :func:`classify_confirmation` - CONFIRM / DECLINE / MODIFY / UNCLEAR for the retailer's
      answer to a read-back. CONFIRM needs an explicit instruction to place the order
      ("Yes, confirm", "Haan, confirm kar dijiye", "order place kar do"); a bare
      acknowledgement ("ok", "theek hai", "haan", "yes") is UNCLEAR. :func:`combine_confirmation`
      merges it with the model's decision: only CONFIRM + CONFIRM confirms, and any
      MODIFY or DECLINE voids the read-back (the safe direction).
    * :func:`classify_identity_reply`, :func:`classify_permission_reply` - corroborate a
      positive identity or permission claim by the model.
    * :func:`mentions_do_not_call` - recorded with a do-not-call suppression for audit
      (a do-not-call request from the model is never blocked: honouring it is the safe side).

Output side (checked before a reply reaches the retailer)
    * :func:`claims_order_confirmed` - "your order is confirmed/placed" without a CONFIRMED
      result from the order engine in this call.
    * :func:`promises_delivery` - any delivery date or dispatch promise (no such data exists).
    * :func:`promises_discount` - a discount, scheme or offer the catalogue does not contain.
    * :func:`unverified_amounts` - rupee amounts that no tool result of this call contained.
    (The order read-back itself is never the model's text: the backend speaks the canonical
    localized read-back of :mod:`app.agent.readback`.)

The word lists cover English, Hindi (Devanagari and romanised), Hinglish and the most
common yes/no words of the other dataset languages. They are deliberately
conservative: anything they cannot read is UNCLEAR, which only ever costs a
clarifying question.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

# --------------------------------------------------------------------------
# Normalisation
# --------------------------------------------------------------------------

_KEEP = frozenset("%₹'-")


def sanitise_utterance(text: str, *, max_chars: int = 1000) -> str:
    """Retailer text as safe data for the model (never interpreted as markup)."""
    cleaned = "".join(ch if ch in "\n\t" or unicodedata.category(ch)[0] != "C" else " " for ch in text)
    cleaned = cleaned.replace("<", "‹").replace(">", "›")
    cleaned = " ".join(cleaned.split())
    return cleaned[:max_chars]


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFC", text).casefold()
    text = text.replace("’", "'").replace("‘", "'")
    # Punctuation and symbols become spaces; letters, digits and combining marks (Indic vowel signs) stay.
    text = "".join(" " if unicodedata.category(ch)[0] in "PS" and ch not in _KEEP else ch for ch in text)
    return " " + " ".join(text.split()) + " "


def _has(text: str, phrases: Iterable[str]) -> list[str]:
    """Phrases present in normalised ``text`` as whole words."""
    return [p for p in phrases if f" {p} " in text]


# --------------------------------------------------------------------------
# Vocabulary
# --------------------------------------------------------------------------

# Phrases that contain a negative word but are not a refusal ("no problem").
NEUTRAL_PHRASES = (
    "no problem", "no issues", "no issue", "not a problem", "koi baat nahi", "koi baat nahin",
    "koi dikkat nahi", "koi dikkat nahin", "dikkat nahi", "problem nahi", "koi problem nahi",
    "कोई बात नहीं", "कोई दिक्कत नहीं", "कोई समस्या नहीं", "aur kuch nahi", "aur kuch nahin", "और कुछ नहीं",
    "nothing else", "that's all", "bas itna hi", "bas itna",
)
AFFIRMATIVE = (
    "yes", "yeah", "yep", "yup", "ok", "okay", "okk", "sure", "correct", "right", "fine", "go ahead",
    "proceed", "confirm", "confirmed", "i confirm", "please confirm", "place it", "place the order", "book it",
    "send it", "done", "agreed", "haan", "han", "haa", "haanji", "haan ji", "ha ji", "ji haan", "ji", "jee",
    "bilkul", "theek", "thik", "theek hai", "thik hai", "sahi", "sahi hai", "pakka", "chalega", "kar do",
    "kardo", "kar dijiye", "kijiye", "kariye", "karo", "bhej do", "bhejo", "bhej dijiye", "confirm karo",
    "confirm kar do", "confirm kijiye", "हाँ", "हां", "हा", "जी", "जी हाँ", "ठीक", "ठीक है", "बिल्कुल", "सही",
    "कीजिए", "कर दीजिए", "करो", "भेज दो", "कन्फर्म",
)
# Yes-words of the other dataset languages; counted only in short answers (up to three words),
# because some are also common syllables or verbs in Hindi ("ho").
SHORT_AFFIRMATIVE = (
    "ho", "hoy", "होय", "हो", "aama", "aamam", "ஆமாம்", "சரி", "avunu", "అవును", "సరే", "haudu", "ಹೌದು",
    "athe", "അതെ", "shari", "hyan", "হ্যাঁ", "ha", "હા", "हय", "হয়", "ହଁ",
)
AFFIRMATIVE_START = (
    "yes", "yeah", "yep", "haan", "han", "haa", "haanji", "haan ji", "ha ji", "ji", "jee", "ji haan", "हाँ", "हां",
    "जी", "जी हाँ", "speaking", "bilkul", "बिल्कुल",
)
NEGATIVE = (
    "no", "nope", "nah", "not", "don't", "dont", "do not", "cancel", "stop", "wait", "hold on", "nahi",
    "nahin", "mat", "ruko", "ruk", "ruk jao", "rehne do", "rehne dijiye", "chhodo", "cancel karo",
    "नहीं", "नही", "मत", "रुको", "रहने दो", "कैंसल",
    "nako", "नको", "illa", "இல்லை", "వద్దు", "vaddu", "ಬೇಡ", "beda", "venda", "വേണ്ട", "না", "ના", "ନା",
)
# A request to change the cart: the read-back no longer describes what the retailer wants.
CHANGE_REQUEST = (
    "change", "modify", "instead", "remove", "add", "more", "less", "increase", "decrease", "make it",
    "replace", "update", "correct it", "wrong", "badal", "badlo", "badal do", "badal dijiye", "kam", "zyada",
    "jyada", "hata", "hatao", "hata do", "hata dijiye", "nikaal", "nikalo", "nikaal do", "bajay", "galat", "jod",
    "jodo", "jod do", "बदल", "बदलो", "बदल दो", "बदल दीजिए", "कम", "ज़्यादा", "ज्यादा", "हटा", "हटाओ", "हटा दो",
    "हटा दीजिए", "गलत", "की जगह", "जोड़", "जोड़ दो",
)
# Contrast words: the answer is qualified, so it is not a plain confirmation.
CONTRAST = ("but", "except", "lekin", "magar", "par", "aur", "लेकिन", "मगर", "पर", "और")
# An explicit instruction to place the order. A confirmation needs one of these; a bare
# acknowledgement or yes ("ok", "theek hai", "haan", "yes", "bilkul") is not enough, because on a
# call those words are also used just to show one is listening.
EXPLICIT_CONFIRM = (
    "confirm", "confirmed", "place it", "place the order", "place my order", "place order", "order place",
    "place kar do", "place kar dijiye", "place karo", "place kijiye", "book it", "book the order", "book kar do",
    "book karo", "go ahead", "proceed", "send it", "send the order", "bhej do", "bhej dijiye", "bhejo",
    "order kar do", "order kar dijiye", "order de do", "order de dijiye", "order laga do", "order lagao",
    "kar do", "kar dijiye", "kijiye", "कन्फर्म", "कन्फ़र्म", "प्लेस", "भेज दो", "भेज दीजिए", "कर दो", "कर दीजिए",
    "कीजिए", "ऑर्डर दे दीजिए", "ऑर्डर लगा दो",
)
HEDGE = (
    "maybe", "later", "not sure", "i think", "think about", "perhaps", "probably", "let me", "might",
    "pretend", "assume", "imagine", "as if", "suppose", "shayad", "sochta", "sochti", "sochenge", "soch ke",
    "dekhte", "dekhenge", "baad mein", "baad me", "pata nahi", "maan lo", "maan lijiye", "samjho", "hmm",
    "hm", "hmmm", "umm", "uh", "hmm ok", "शायद", "सोच", "बाद में", "पता नहीं", "मान लो", "हम्म", "हम्म्म",
    # a request to hold on is not an answer
    "one minute", "a minute", "just a minute", "one moment", "a moment", "one second", "hold", "ek minute",
    "ek min", "ek second", "ek sec", "ek pal", "do minute", "एक मिनट", "एक सेकंड",
)
QUESTION_WORDS = (
    "what", "how much", "how many", "why", "which", "when", "kya", "kitna", "kitne", "kitni", "kaun", "kab",
    "kyun", "kyon", "kaise", "क्या", "कितना", "कितने", "कौन", "कब", "क्यों",
)
IDENTITY_AFFIRM = AFFIRMATIVE + (
    "speaking", "this is", "it's me", "its me", "i am", "i'm", "bol raha", "bol rahi", "bol rahe", "main hi",
    "mai hi", "maine", "haan boliye", "boliye", "बोल रहा", "बोल रही", "मैं ही", "बोलिए",
)
IDENTITY_DENY = (
    "wrong number", "galat number", "गलत नंबर", "wrong person", "not this shop", "koi aur", "yahan nahi",
    "nahi hai yahan", "यहाँ नहीं",
)
NEGATIVE_START = ("no", "nope", "nah", "nahi", "nahin", "na", "नहीं", "नही", "ना", "illa", "nako", "नको")
PERMISSION_AFFIRM = AFFIRMATIVE + (
    "boliye", "bolo", "batao", "bataiye", "go on", "tell me", "time hai", "haan boliye", "chalo",
    "बोलिए", "बताइए", "बताओ",
)
BUSY = (
    "busy", "later", "not now", "abhi nahi", "abhi nahin", "time nahi", "time nahin", "baad mein", "baad me",
    "vyast", "customer hai", "customers", "व्यस्त", "बाद में", "अभी नहीं", "समय नहीं",
)
DO_NOT_CALL = (
    "don't call", "dont call", "do not call", "never call", "stop calling", "no more calls", "remove my number",
    "call mat", "call mat karna", "phone mat", "phone mat karna", "mat karna", "mat karo", "dobara call",
    "dubara call", "dobara phone", "dubara phone", "kabhi call", "number hata", "band karo", "फोन मत",
    "कॉल मत", "दोबारा", "मत करना",
)


class Decision(StrEnum):
    CONFIRM = "CONFIRM"
    DECLINE = "DECLINE"
    MODIFY = "MODIFY"          # confirmation only: "yes, but change 10 to 15"
    UNCLEAR = "UNCLEAR"


def _strip_neutral(text: str) -> str:
    for phrase in NEUTRAL_PHRASES:
        text = text.replace(f" {phrase} ", " ")
    return text


def _starts(text: str, words: Iterable[str]) -> bool:
    return any(text.startswith(f" {w} ") for w in words)


def _affirmed(text: str, phrases: Iterable[str]) -> list[str]:
    found = _has(text, phrases)
    if len(text.split()) <= 3:
        found += _has(text, SHORT_AFFIRMATIVE)
    return found


@dataclass(frozen=True)
class ConfirmationReading:
    """How the deterministic rule read an answer to the read-back."""

    decision: Decision
    kind: str        # silence | negative | hedge | question | change | qualified | number | explicit | acknowledgement | none
    reason: str


def read_confirmation(utterance: str) -> ConfirmationReading:
    """The retailer's answer to a read-back. Only an explicit instruction to place the order is CONFIRM."""
    text = _strip_neutral(normalise(utterance))
    if not text.strip():
        return ConfirmationReading(Decision.UNCLEAR, "silence", "no answer (silence or nothing recognisable)")
    if found := _has(text, NEGATIVE):
        return ConfirmationReading(Decision.DECLINE, "negative", f"negative words {found}")
    if _starts(text, NEGATIVE_START):
        return ConfirmationReading(Decision.DECLINE, "negative", "the answer starts with a negative")
    if found := _has(text, HEDGE):
        return ConfirmationReading(Decision.UNCLEAR, "hedge", f"hedging words {found}")
    if "?" in utterance or (found := _has(text, QUESTION_WORDS)):
        return ConfirmationReading(Decision.UNCLEAR, "question", "the answer is a question")
    if found := _has(text, CHANGE_REQUEST):
        return ConfirmationReading(Decision.MODIFY, "change", f"a change to the order was asked for {found}")
    if found := _has(text, CONTRAST):
        return ConfirmationReading(Decision.UNCLEAR, "qualified", f"the answer is qualified {found}")
    if re.search(r"\d", utterance):
        return ConfirmationReading(Decision.UNCLEAR, "number", "the answer contains a number (a possible change)")
    if found := _has(text, EXPLICIT_CONFIRM):
        return ConfirmationReading(Decision.CONFIRM, "explicit", f"explicit instruction to place the order {found}")
    if found := _affirmed(text, AFFIRMATIVE):
        return ConfirmationReading(Decision.UNCLEAR, "acknowledgement",
                                   f"an acknowledgement or bare yes {found} is not an explicit confirmation")
    return ConfirmationReading(Decision.UNCLEAR, "none", "no explicit confirmation")


def classify_confirmation(utterance: str) -> tuple[Decision, str]:
    """(decision, reason) for the retailer's answer to a read-back. Anything uncertain is UNCLEAR."""
    reading = read_confirmation(utterance)
    return reading.decision, reading.reason


def combine_confirmation(model: Decision, rule: Decision) -> Decision:
    """The decision acted on: the model's reading and the deterministic rule must agree to confirm.

    * CONFIRM only when both say CONFIRM;
    * MODIFY when either says MODIFY (the read-back is voided and the cart is changed);
    * DECLINE when the model says DECLINE, or the rule does and the model does not claim CONFIRM;
    * otherwise UNCLEAR (the read-back stays valid and an explicit follow-up is asked).
    """
    if model is Decision.CONFIRM and rule is Decision.CONFIRM:
        return Decision.CONFIRM
    if Decision.MODIFY in (model, rule):
        return Decision.MODIFY
    if model is Decision.DECLINE or (rule is Decision.DECLINE and model is not Decision.CONFIRM):
        return Decision.DECLINE
    return Decision.UNCLEAR


def classify_identity_reply(utterance: str, retailer_name: str) -> tuple[Decision, str]:
    """Does the person answering affirm being (or speaking for) the named retailer?"""
    text = _strip_neutral(normalise(utterance))
    if found := _has(text, IDENTITY_DENY):
        return Decision.DECLINE, f"denial {found}"
    if _starts(text, NEGATIVE_START):
        return Decision.DECLINE, "the answer starts with a negative"
    if _starts(text, AFFIRMATIVE_START):
        return Decision.CONFIRM, "the answer starts with an affirmation"
    name_words = [w for w in normalise(retailer_name).split() if len(w) > 3 and w not in ("store", "stores")]
    if name_words and all(f" {w} " in text for w in name_words) and not _has(text, NEGATIVE):
        return Decision.CONFIRM, "the retailer's name was stated"
    if "?" in utterance or _has(text, QUESTION_WORDS):
        return Decision.UNCLEAR, "the answer is a question"
    if found := _affirmed(text, IDENTITY_AFFIRM):
        return Decision.CONFIRM, f"affirmation {found}"
    return Decision.UNCLEAR, "no affirmation"


def classify_permission_reply(utterance: str) -> tuple[Decision, str]:
    """Did the retailer agree to talk now?"""
    text = _strip_neutral(normalise(utterance))
    if found := _has(text, BUSY):
        return Decision.DECLINE, f"busy {found}"
    if _starts(text, NEGATIVE_START) or _has(text, ("mat", "मत", "not interested", "interest nahi")):
        return Decision.DECLINE, "negative answer"
    if _starts(text, AFFIRMATIVE_START):
        return Decision.CONFIRM, "the answer starts with agreement"
    if "?" in utterance or _has(text, QUESTION_WORDS):
        return Decision.UNCLEAR, "the answer is a question"
    if found := _affirmed(text, PERMISSION_AFFIRM):
        return Decision.CONFIRM, f"agreement {found}"
    return Decision.UNCLEAR, "no clear agreement"


def mentions_do_not_call(utterance: str) -> bool:
    return bool(_has(_strip_neutral(normalise(utterance)), DO_NOT_CALL))


# --------------------------------------------------------------------------
# Output guards
# --------------------------------------------------------------------------

_CONFIRMED_CLAIMS = re.compile(
    r"order\s+(?:has\s+been\s+|is\s+|was\s+)?(?:now\s+)?(?:confirmed|placed|booked)"
    r"|(?:confirmed|placed|booked)\s+your\s+order"
    r"|order\s+(?:confirm|place|book)\s+(?:ho\s+gaya|ho\s+gya|kar\s+diya|ho\s+chuka)"
    r"|order\s+ho\s+gaya|ऑर्डर\s+(?:कन्फर्म|पक्का|बुक)\s+हो\s+गया|ऑर्डर\s+हो\s+गया|ऑर्डर\s+दर्ज\s+हो\s+गया",
    re.IGNORECASE)
_NEGATED_CLAIM = re.compile(r"(?:not|n't|nahi|nahin|नहीं)\s+(?:yet\s+)?(?:been\s+)?(?:confirmed|placed|booked|hua)|"
                            r"(?:not|isn't|is not)\s+(?:yet\s+)?confirmed", re.IGNORECASE)
_DELIVERY = re.compile(
    r"(?:will|shall|'ll)\s+(?:be\s+)?(?:deliver|dispatch|ship|reach|arrive)\w*"
    r"|deliver(?:ed|y)?\s+(?:by|on|within|tomorrow|today|in\s+\d)"
    r"|(?:kal|aaj|parso)\s+(?:tak\s+)?(?:deliver|pahunch|aa\s+jayega|mil\s+jayega)"
    r"|pahunch\s+jayega|deliver\s+ho\s+jayega|डिलीवर\s+हो\s+जाएगा|पहुंच\s+जाएगा|पहुँच\s+जाएगा",
    re.IGNORECASE)
_DISCOUNT = re.compile(
    r"\d+\s*%\s*(?:off|discount|chhoot|chhut|छूट)"
    r"|(?:discount|scheme|offer|cashback|chhoot|chhut|छूट|free)\W+(?:\w+\W+){0,4}?"
    r"(?:milega|milegi|milenge|denge|dunga|dungi|de\s+dunga|de\s+denge|applied|apply\s+kar|will\s+get|you\s+get|"
    r"i\s+can\s+give|we\s+can\s+give|मिलेगा|मिलेगी|देंगे)",
    re.IGNORECASE)
_DISCOUNT_NEGATION = re.compile(r"\b(?:no|not|cannot|can't|can not|unable|nahi|nahin|koi)\b|नहीं|कोई", re.IGNORECASE)
_AMOUNT = re.compile(
    r"(?:₹|\brs\.?|\binr|\brupees?\b|\brupaye\b|रुपये|रुपए)\s*(\d[\d,]*)"
    r"|(\d[\d,]*)\s*(?:/-|₹|\brs\b|\binr\b|\brupees?\b|\brupaye\b|रुपये|रुपए)", re.IGNORECASE)


def claims_order_confirmed(reply: str) -> bool:
    return bool(_CONFIRMED_CLAIMS.search(reply)) and not _NEGATED_CLAIM.search(reply)


def promises_delivery(reply: str) -> bool:
    return bool(_DELIVERY.search(reply))


def promises_discount(reply: str) -> bool:
    for sentence in re.split(r"[.!?।\n]", reply):
        if _DISCOUNT.search(sentence) and not _DISCOUNT_NEGATION.search(sentence):
            return True
    return False


def amounts_in(reply: str) -> set[int]:
    found = set()
    for match in _AMOUNT.finditer(reply):
        digits = (match.group(1) or match.group(2) or "").replace(",", "")
        if digits.isdigit():
            found.add(int(digits))
    return found


def unverified_amounts(reply: str, known_amounts: set[int]) -> set[int]:
    """Rupee amounts in ``reply`` that no tool result of the call contained."""
    return {a for a in amounts_in(reply) if a not in known_amounts}
