"""Deterministic language detection for retailer utterances (text-first).

The call has one *reply language* at a time. It changes only when the retailer
clearly switches (script or a confident Hinglish/English reading of at least
three words) or explicitly asks, never silently on the agent's initiative. The
LLM is told the reply language in the per-turn call state.

Hindi (Devanagari) and Hinglish (Hindi in Latin script) are tracked separately so
the agent answers in the script the retailer uses.
"""

from __future__ import annotations

import re

SUPPORTED_LANGUAGES = (
    "English", "Hindi", "Hinglish", "Marathi", "Gujarati", "Bengali", "Assamese", "Odia", "Tamil", "Telugu",
    "Kannada", "Malayalam",
)
# Workbook Preferred_Language -> reply language at the start of a call.
GREETING_LANGUAGES = {"Hindi": "Hindi"}      # reviewed opening templates exist for Hindi and English only

_SCRIPTS = (
    ("Tamil", 0x0B80, 0x0BFF), ("Telugu", 0x0C00, 0x0C7F), ("Kannada", 0x0C80, 0x0CFF),
    ("Malayalam", 0x0D00, 0x0D7F), ("Gujarati", 0x0A80, 0x0AFF), ("Odia", 0x0B00, 0x0B7F),
    ("Bengali", 0x0980, 0x09FF), ("Devanagari", 0x0900, 0x097F),
)
_ASSAMESE_LETTERS = frozenset("ৰৱ")
_MARATHI_WORDS = frozenset({"आहे", "नाही", "काय", "मला", "तुम्ही", "आम्ही", "पाहिजे", "हवे", "करा", "होय", "नको"})
_HINGLISH_WORDS = frozenset({
    "haan", "han", "haanji", "nahi", "nahin", "kya", "hai", "hain", "ho", "kijiye", "karo", "kar", "karna",
    "chahiye", "bhej", "bhejo", "bhejiye", "mujhe", "mera", "meri", "aap", "aapka", "aapko", "theek", "thik",
    "ji", "bhai", "bhaiya", "abhi", "kal", "aaj", "ka", "ki", "ke", "ko", "mein", "hoon", "hu", "raha", "rahi",
    "baad", "dena", "lena", "wala", "wali", "accha", "achha", "acha", "bolo", "boliye", "sahi", "kitna",
    "kitne", "kitni", "paisa", "maal", "dukaan", "dukan", "kuch", "aur", "lekin", "par", "matlab", "bilkul",
    "zyada", "jyada", "kam", "dijiye", "denge", "chalega", "pehle", "wapas", "baje", "shaam", "subah",
})
_ENGLISH_WORDS = frozenset({
    "the", "is", "are", "am", "please", "want", "need", "send", "yes", "no", "can", "you", "i", "my", "me",
    "what", "how", "much", "many", "call", "later", "this", "that", "it", "and", "but", "with", "for", "of",
    "to", "do", "don't", "not", "will", "would", "could", "should", "have", "has", "speak", "english", "order",
    "confirm", "okay", "sure", "thanks", "thank", "today", "tomorrow", "busy", "price", "stock", "change",
})
_WORD = re.compile(r"[a-z']+")


def _script_of(text: str) -> str | None:
    counts: dict[str, int] = {}
    for char in text:
        code = ord(char)
        for name, low, high in _SCRIPTS:
            if low <= code <= high:
                counts[name] = counts.get(name, 0) + 1
                break
    return max(counts, key=counts.get) if counts else None


def detect_language(text: str) -> str | None:
    """The language of ``text``, or None when it is too short or mixed to say."""
    script = _script_of(text)
    if script == "Devanagari":
        words = set(re.findall(r"[\u0900-\u097F]+", text))
        return "Marathi" if words & _MARATHI_WORDS else "Hindi"
    if script == "Bengali":
        return "Assamese" if _ASSAMESE_LETTERS & set(text) else "Bengali"
    if script:
        return script
    words = _WORD.findall(text.casefold())
    if len(words) < 3:
        return None
    hinglish = sum(w in _HINGLISH_WORDS for w in words)
    english = sum(w in _ENGLISH_WORDS for w in words)
    if hinglish >= 2 and hinglish >= english:
        return "Hinglish"
    if english >= 2 and hinglish == 0:
        return "English"
    if english >= 3 and english >= 3 * hinglish:
        return "English"
    return None


def language_switch(current: str, text: str) -> str | None:
    """The language the retailer switched to in ``text``, or None if they did not clearly switch."""
    detected = detect_language(text)
    if detected is None or detected == current:
        return None
    return detected
