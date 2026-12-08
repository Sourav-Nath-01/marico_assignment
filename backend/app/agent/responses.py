"""Deterministic texts the backend speaks itself (no model involved).

Reviewed templates exist for English and Hindi (Devanagari) and Hinglish. For the
other dataset languages the opening is in English with an offer to continue in
the retailer's language; the model then replies in that language. (Fixed
regional templates should be written and reviewed by native speakers before
production; see docs/conversation_design.md.) The order read-back and the
confirmation follow-up live in :mod:`app.agent.readback`, which refuses an
unsupported language instead of substituting one.
"""

from __future__ import annotations

_GREETING = {
    "Hindi": ("नमस्ते! मैं Marico की ओर से एक AI सेल्स असिस्टेंट हूँ, यह एक स्वचालित कॉल है। "
              "क्या मेरी बात {name} से हो रही है?"),
    "English": ("Hello! I'm an AI sales assistant calling on behalf of Marico; this is an automated call. "
                "Am I speaking with {name}?"),
}
_LANGUAGE_OFFER = " I can also continue in {preferred}, Hindi or English, whichever you prefer."

_TEXTS: dict[str, dict[str, str]] = {
    "call_ended": {
        "English": "This call has ended. Thank you.",
        "Hindi": "यह कॉल समाप्त हो चुकी है। धन्यवाद।",
        "Hinglish": "Yeh call khatam ho chuki hai. Dhanyavaad.",
    },
    "repeat_please": {
        "English": "Sorry, I had a technical problem and missed that. Could you please say it again?",
        "Hindi": "माफ़ कीजिए, तकनीकी दिक्कत की वजह से मैं सुन नहीं पाया। क्या आप दोबारा बता सकते हैं?",
        "Hinglish": "Maaf kijiye, technical dikkat ki wajah se main sun nahi paya. Kya aap dobara bata sakte hain?",
    },
    "service_failure_end": {
        "English": "I'm sorry, I have a technical problem and have to end this call. Nothing has been "
                   "confirmed. A Marico representative has been asked to follow up with you.",
        "Hindi": "माफ़ कीजिए, तकनीकी समस्या के कारण मुझे यह कॉल समाप्त करनी पड़ रही है। कोई ऑर्डर कन्फर्म "
                 "नहीं हुआ है। Marico के प्रतिनिधि को आपसे संपर्क करने के लिए कह दिया गया है।",
        "Hinglish": "Maaf kijiye, technical problem ki wajah se mujhe yeh call khatam karni pad rahi hai. Koi "
                    "order confirm nahi hua hai. Marico ke representative ko aapse sampark karne ko keh diya hai.",
    },
    "service_failure_end_after_order": {
        "English": "I'm sorry, I have a technical problem and have to end this call. The order you confirmed "
                   "stands; nothing else was changed. A Marico representative has been asked to follow up with you.",
        "Hindi": "माफ़ कीजिए, तकनीकी समस्या के कारण मुझे यह कॉल समाप्त करनी पड़ रही है। आपका कन्फर्म किया हुआ ऑर्डर "
                 "बना रहेगा; और कुछ नहीं बदला गया। Marico के प्रतिनिधि को आपसे संपर्क करने के लिए कह दिया गया है।",
        "Hinglish": "Maaf kijiye, technical problem ki wajah se mujhe yeh call khatam karni pad rahi hai. Aapka "
                    "confirm kiya hua order bana rahega; aur kuch nahi badla. Marico ke representative ko aapse "
                    "sampark karne ko keh diya hai.",
    },
    "goodbye": {
        "English": "Thank you for your time. Goodbye.",
        "Hindi": "आपके समय के लिए धन्यवाद। नमस्ते।",
        "Hinglish": "Aapke samay ke liye dhanyavaad. Namaste.",
    },
    "do_not_call_goodbye": {
        "English": "Understood. You will not be called again. Sorry for the disturbance. Goodbye.",
        "Hindi": "समझ गया। आपको दोबारा कॉल नहीं किया जाएगा। परेशानी के लिए माफ़ी। नमस्ते।",
        "Hinglish": "Samajh gaya. Aapko dobara call nahi kiya jayega. Pareshani ke liye maafi. Namaste.",
    },
    "service_failure_end_unverified": {
        "English": "I'm sorry, I have a technical problem and have to end this call. Thank you for your time.",
        "Hindi": "माफ़ कीजिए, तकनीकी समस्या के कारण मुझे यह कॉल समाप्त करनी पड़ रही है। आपके समय के लिए धन्यवाद।",
        "Hinglish": "Maaf kijiye, technical problem ki wajah se mujhe yeh call khatam karni pad rahi hai. "
                    "Aapke samay ke liye dhanyavaad.",
    },
    "not_confirmed": {
        "English": "your order is not confirmed yet.",
        "Hindi": "आपका ऑर्डर अभी कन्फर्म नहीं हुआ है।",
        "Hinglish": "aapka order abhi confirm nahi hua hai.",
    },
    "no_discount": {
        "English": "I can't offer any discount or scheme; orders use the distributor billing price. "
                   "I can pass your request to a sales representative.",
        "Hindi": "मैं कोई छूट या स्कीम नहीं दे सकता; ऑर्डर डिस्ट्रीब्यूटर बिलिंग प्राइस पर ही होता है। "
                 "मैं आपकी बात सेल्स प्रतिनिधि तक पहुँचा सकता हूँ।",
        "Hinglish": "main koi discount ya scheme nahi de sakta; order distributor billing price par hi "
                    "hota hai. Main aapki request sales representative tak pahuncha sakta hoon.",
    },
    "no_delivery_promise": {
        "English": "I can't promise a delivery date; your distributor arranges delivery.",
        "Hindi": "मैं डिलीवरी की तारीख का वादा नहीं कर सकता; डिलीवरी आपका डिस्ट्रीब्यूटर करता है।",
        "Hinglish": "main delivery ki date promise nahi kar sakta; delivery aapka distributor karta hai.",
    },
    "check_figure": {
        "English": "Sorry, let me check that figure before I give it to you. What would you like to do next?",
        "Hindi": "माफ़ कीजिए, वह आँकड़ा बताने से पहले मुझे जाँचना होगा। आप आगे क्या करना चाहेंगे?",
        "Hinglish": "Maaf kijiye, woh figure batane se pehle mujhe check karna hoga. Aap aage kya karna chahenge?",
    },
}


def greeting(retailer_name: str, preferred_language: str) -> tuple[str, str]:
    """(opening line, reply language). The opening always discloses that this is an AI call."""
    if preferred_language == "Hindi":
        return _GREETING["Hindi"].format(name=retailer_name), "Hindi"
    text = _GREETING["English"].format(name=retailer_name)
    if preferred_language != "English":
        text += _LANGUAGE_OFFER.format(preferred=preferred_language)
    return text, "English"


_CLARIFY = {"English": "To be clear: ", "Hindi": "स्पष्ट कर दूँ: ", "Hinglish": "Clear kar doon: "}


def text(key: str, language: str) -> str:
    variants = _TEXTS[key]
    return variants.get(language) or variants["English"]


def clarification(keys: list[str], language: str) -> str:
    """One "To be clear: ..." reply built from correction texts (used when a model reply is withheld)."""
    prefix = _CLARIFY.get(language, _CLARIFY["English"])   # text() falls back to English the same way
    return prefix + " ".join(text(key, language) for key in keys)
