"""The demonstration catalogue: the ten demo calls of the Phase 5 brief.

Eight reuse Phase 4 scenarios unchanged; two are added here (an all-Hindi and an
all-English R039 order), built from the same scripted-model helpers and checked by the
same scenario runner (``tests/test_api_demos.py``). In SIMULATED mode the console plays
a scenario's retailer lines (typed or spoken) against its scripted model responses; the
real orchestrator, tools, order engine and database run underneath.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.agent.scenarios import (
    SCENARIOS,
    SCENARIOS_BY_ID,
    Scenario,
    add,
    check,
    confirm,
    confirmed_exactly,
    goodbye,
    outcome_is,
    readback,
    turn,
)
from app.agent.scripted_provider import call, calls, say

HI_ASK_PERMISSION = "धन्यवाद! क्या अभी आपके ऑर्डर के बारे में दो मिनट बात कर सकते हैं?"
HI_PERSONALISED = "धन्यवाद। मैंने आपके पिछले ऑर्डर देख लिए हैं। आज आपको क्या भेजूँ?"
HI_CONFIRMED = ("आपका ऑर्डर कन्फर्म हो गया है और स्टॉक रिज़र्व कर दिया गया है। डिस्ट्रीब्यूटर के सिस्टम की पुष्टि "
                "अभी बाकी है।")
EN_ASK_PERMISSION = "Thank you. Do you have two minutes to talk about your order?"
EN_PERSONALISED = "Thank you. I have looked at your recent orders. What would you like to order today?"
EN_CONFIRMED = ("Your order is confirmed and the stock is reserved. It is queued for your distributor's system, "
                "which has not acknowledged it yet.")

HINDI_ORDER = Scenario(
    "D01", "Normal Hindi ordering", "R039",
    "R039 Anand Stores (preferred language Hindi) orders Parachute 500 ml entirely in Hindi (Devanagari).",
    ("demo 1: normal Hindi ordering",),
    (turn("हाँ जी, आनंद स्टोर्स बोल रहा हूँ।", call("verify_retailer", outcome="CONFIRMED_RETAILER"),
          say(HI_ASK_PERMISSION)),
     turn("हाँ, बताइए, दो मिनट है।", call("record_conversation_permission", decision="GRANTED"),
          calls(("get_retailer_context", {}), ("get_recommendations", {})), say(HI_PERSONALISED)),
     turn("पैराशूट 500 ml का स्टॉक कम है, 20 पीस भेज दीजिए।",
          call("resolve_product", product_text="Parachute 500 ml"), *add("P001", 20), *readback()),
     confirm("हाँ, कन्फर्म कर दीजिए।", reply=HI_CONFIRMED),
     goodbye("बस इतना ही, धन्यवाद।", reply="धन्यवाद, नमस्ते!")),
    (outcome_is("ORDER_CONFIRMED"),
     confirmed_exactly({"P001": 20}),
     check("the whole call stayed in Hindi", lambda r: r.agent.session.current_language == "Hindi"),
     check("the read-back was the Hindi template with the engine's figures",
           lambda r: "20 पीस, ₹176 प्रति पीस = ₹3520" in r.results[2].reply and "कुल: ₹3520" in r.results[2].reply),
     check("the confirmation followed the read-back on a later turn",
           lambda r: r.tool("prepare_order_readback", ok=True)[0].turn
           < r.tool("record_confirmation_decision", code="CONFIRMED")[0].turn)),
)

ENGLISH_ORDER = Scenario(
    "D02", "English conversation", "R039",
    "R039 answers the Hindi greeting in English and asks to continue in English; the order and read-back are in "
    "English.",
    ("demo 2: R039 English conversation",),
    (turn("Yes, this is Anand Stores. Please continue in English.",
          call("verify_retailer", outcome="CONFIRMED_RETAILER"), say(EN_ASK_PERMISSION)),
     turn("Yes, go ahead, I have two minutes.", call("record_conversation_permission", decision="GRANTED"),
          calls(("get_retailer_context", {}), ("get_recommendations", {})), say(EN_PERSONALISED)),
     turn("Send 12 pieces of Parachute 500 ml.", call("resolve_product", product_text="Parachute 500 ml"),
          *add("P001", 12), *readback()),
     confirm("Yes, confirm the order.", reply=EN_CONFIRMED),
     goodbye("That's all, thank you.", reply="Thank you for your time. Goodbye!")),
    (outcome_is("ORDER_CONFIRMED"),
     confirmed_exactly({"P001": 12}),
     check("the call switched from Hindi to English on the first reply and stayed in English",
           lambda r: r.start.language == "Hindi" and r.results[0].language == "English"
           and r.agent.session.current_language == "English"),
     check("the read-back was the English template with the engine's figures",
           lambda r: "12 pieces at INR 176 each = INR 2112" in r.results[2].reply
           and "Total: INR 2112" in r.results[2].reply)),
)

PHASE5_SCENARIOS: tuple[Scenario, ...] = (HINDI_ORDER, ENGLISH_ORDER)


@dataclass(frozen=True)
class DemoCase:
    number: int
    title: str
    scenario_id: str
    highlights: str

    @property
    def scenario(self) -> Scenario:
        return ALL_SCENARIOS_BY_ID[self.scenario_id]


ALL_SCENARIOS: tuple[Scenario, ...] = (*PHASE5_SCENARIOS, *SCENARIOS)
ALL_SCENARIOS_BY_ID: dict[str, Scenario] = {**{s.scenario_id: s for s in PHASE5_SCENARIOS}, **SCENARIOS_BY_ID}

DEMOS: tuple[DemoCase, ...] = (
    DemoCase(1, "R039 normal Hindi ordering", "D01", "AI disclosure, identity, permission, history, Hindi read-back, "
             "explicit confirmation"),
    DemoCase(2, "R039 English conversation", "D02", "the retailer asks for English; English read-back"),
    DemoCase(3, "Hindi-to-English language switch", "CS05", "the language changes mid-call; the cart is kept"),
    DemoCase(4, "Ambiguous Parachute SKU", "CS12", "'Parachute small bottle' matches several SKUs: one question, "
             "no guess"),
    DemoCase(5, "Saffola Gold 10-litre ambiguity", "T08", "10 litres = 10 x 1 L or 2 x 5 L; pack and packaging are "
             "asked, never assumed"),
    DemoCase(6, "Out-of-stock product", "CS03", "the engine refuses an unavailable SKU; one in-stock alternative"),
    DemoCase(7, "Quantity correction", "CS04", "10 changed to 15 after the read-back: old read-back voided, fresh "
             "read-back"),
    DemoCase(8, "Retailer complaint", "CS06", "complaint recorded with a HIGH escalation; selling stops"),
    DemoCase(9, "Callback request", "CS02", "busy retailer: callback queued for a person, no promised time"),
    DemoCase(10, "Do-not-call retailer R001", "T05", "blocked before any speech or model request"),
)
DEMOS_BY_SCENARIO = {d.scenario_id: d for d in DEMOS}
