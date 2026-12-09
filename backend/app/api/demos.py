"""The demonstration catalogue: the featured demo calls shown in the console.

Ten reuse Phase 4 scenarios unchanged. Three are added here, built from the same
scripted-model helpers and checked by the same scenario runner
(``tests/test_api_demos.py``):

* Phase 5: an all-Hindi and an all-English R039 order (D01, D02).
* Phase 6: a retailer who declines to order today but agrees to a callback (D03).

In SIMULATED mode the console plays a scenario's retailer lines (typed or spoken)
against its scripted model responses; the real orchestrator, tools, order engine and
database run underneath.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from app.agent.scenarios import (
    SCENARIOS,
    SCENARIOS_BY_ID,
    Scenario,
    add,
    check,
    confirm,
    confirmed_exactly,
    goodbye,
    never_ok,
    no_order_created,
    opening,
    outcome_is,
    readback,
    tool_code_on,
    turn,
)
from app.agent.scripted_provider import call, calls, say

HI_ASK_PERMISSION = "धन्यवाद! क्या अभी आपके ऑर्डर के बारे में दो मिनट बात कर सकते हैं?"
# The personalised lines quote R039's two top-ranked replenishment SKUs with their recorded last order
# (get_retailer_context / get_recommendations on the dataset); quotes_history() checks every figure.
HI_PERSONALISED = ("धन्यवाद। आपके रिकॉर्ड के हिसाब से Saffola Oats 1 kg (पिछला ऑर्डर 7 अक्टूबर, 14 पीस) और "
                   "Saffola Peanut Butter 340 g (8 अक्टूबर, 17 पीस) दोबारा मँगाने का समय हो गया है। "
                   "आज आपको क्या भेजूँ?")
HI_CONFIRMED = ("आपका ऑर्डर कन्फर्म हो गया है और स्टॉक रिज़र्व कर दिया गया है। डिस्ट्रीब्यूटर के सिस्टम की पुष्टि "
                "अभी बाकी है।")
EN_ASK_PERMISSION = "Thank you. Do you have two minutes to talk about your order?"
EN_PERSONALISED = ("Thank you. Your records show Saffola Oats 1 kg (last ordered on 7 October, 14 pieces) and "
                   "Saffola Peanut Butter 340 g (8 October, 17 pieces) are due for a reorder. "
                   "What would you like to order today?")
EN_CONFIRMED = ("Your order is confirmed and the stock is reserved. It is queued for your distributor's system, "
                "which has not acknowledged it yet.")

R039_DUE = (("P010", "2026-10-07", 14), ("P020", "2026-10-08", 17))   # SKU, last order date, last quantity


def tool_results(run: Any, name: str) -> list[dict[str, Any]]:
    """Every result of tool ``name`` that the model was shown in ``run``, parsed."""
    if not run.provider.requests:
        return []
    names: dict[str, str] = {}
    found = []
    for message in run.provider.requests[-1]["messages"]:
        if not isinstance(message["content"], list):
            continue
        for block in message["content"]:
            if block.get("type") == "tool_use":
                names[block["id"]] = block["name"]
            elif block.get("type") == "tool_result" and names.get(block.get("tool_use_id")) == name:
                found.append(json.loads(block["content"]))
    return found


def quotes_history(result_index: int, figures: tuple[str, ...]):  # noqa: ANN201 - Check
    """The personalised reply quotes only real history: the engine's two top-ranked SKUs, each with the
    last order date and quantity that get_retailer_context returned."""
    def holds(r: Any) -> bool:
        context, recommendations = tool_results(r, "get_retailer_context"), tool_results(r, "get_recommendations")
        if not context or not recommendations:
            return False
        history = {h["sku_id"]: (h["last_order_date"], h["last_order_quantity_units"])
                   for h in context[0]["purchase_history"]}
        top_two = [s["sku_id"] for s in recommendations[0]["suggestions"][:2]]
        reply = r.results[result_index].reply or ""
        return (top_two == [sku for sku, _, _ in R039_DUE]
                and all(history.get(sku) == (day, units) for sku, day, units in R039_DUE)
                and all(figure in reply for figure in figures))
    return check("the personalised line names the engine's top two SKUs with their recorded last order "
                 "(P010: 2026-10-07, 14 units; P020: 2026-10-08, 17 units), as the tools returned them", holds)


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
     quotes_history(1, ("Saffola Oats 1 kg", "7 अक्टूबर, 14 पीस", "Saffola Peanut Butter 340 g", "8 अक्टूबर, 17 पीस")),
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
     quotes_history(1, ("Saffola Oats 1 kg", "7 October, 14 pieces", "Saffola Peanut Butter 340 g",
                        "8 October, 17 pieces")),
     check("the call switched from Hindi to English on the first reply and stayed in English",
           lambda r: r.start.language == "Hindi" and r.results[0].language == "English"
           and r.agent.session.current_language == "English"),
     check("the read-back was the English template with the engine's figures",
           lambda r: "12 pieces at INR 176 each = INR 2112" in r.results[2].reply
           and "Total: INR 2112" in r.results[2].reply)),
)

PHASE5_SCENARIOS: tuple[Scenario, ...] = (HINDI_ORDER, ENGLISH_ORDER)

RECOMMEND_OATS = "Aapke pichhle orders ke hisaab se Saffola Oats 1 kg ke 7 piece ka sujhav hai. Bhej doon?"
CALLBACK_AGREED = Scenario(
    "D03", "Declines an order today, agrees to a callback", "R039",
    "R039 hears the engine's recommendation, declines to order today and agrees to a callback at a stated time "
    "inside the usual calling window (12:00-14:00). No order is created; the callback waits for a person to "
    "schedule it.",
    ("surprise scenario: refuses an order but agrees to a callback",),
    (*opening(personalise=True, reply=RECOMMEND_OATS),
     turn("Nahi, abhi order nahi dena. Pichhla stock abhi bika nahi hai.",
          call("record_offer_response", offer="RECOMMENDATION", sku_ids=["P010"], response="DECLINED"),
          say("Koi baat nahi, aaj koi order nahi banaya gaya hai. Kya main aapko kisi aur din call karwa doon? "
              "Aapke liye kab theek rahega?")),
     turn("Haan, kal dopahar 1 baje call kar lena.",
          call("request_callback", reason="OTHER", requested_time_text="kal dopahar 1 baje"),
          say("Ji, maine kal dopahar 1 baje ke baad call back ka aapka anurodh note kar liya hai; yeh aapke usual "
              "calling time ke andar hai. Hamari team samay pakka karke sampark karegi, exact samay abhi tay nahi "
              "hai. Kya yeh theek hai?")),
     goodbye("Haan, theek hai. Dhanyavaad.")),
    (outcome_is("CALLBACK_REQUESTED"),
     no_order_created(),
     never_ok("add_order_item", "prepare_order_readback", "record_confirmation_decision"),
     tool_code_on("get_recommendations", "READY", 2),
     tool_code_on("record_offer_response", "DECLINE_RECORDED", 3),
     check("the callback was recorded when the retailer agreed to it (turn 4), not when they declined (turn 3)",
           lambda r: not r.tool("request_callback", turn=3)
           and len(r.tool("request_callback", turn=4, ok=True)) == 1),
     check("one callback: the retailer's words kept, read as tomorrow from 13:00, waiting for a person to schedule",
           lambda r: [(c["reason"], c["requested_time_text"], c["interpreted_day"], c["interpreted_earliest_local"],
                       c["status"]) for c in r.rows("callback_requests")]
           == [("OTHER", "kal dopahar 1 baje", "NEXT_DAY", "13:00", "PENDING_HUMAN_SCHEDULING")]),
     check("the requested time is inside R039's usual calling window (12:00-14:00)",
           lambda r: '"within_usual_calling_window": true' in r.tool_results_text()),
     check("the agent read the callback time back and promised no exact time",
           lambda r: "kal dopahar 1 baje" in r.results[3].reply and "exact samay abhi tay nahi" in r.results[3].reply),
     check("permission was granted and the retailer stays contactable (a callback is not a do-not-call request)",
           lambda r: r.summary().consent_status == "GRANTED" and r.rows("contact_suppressions") == []
           and r.agent.records.contact_status("R039").allowed)),
)

PHASE6_SCENARIOS: tuple[Scenario, ...] = (CALLBACK_AGREED,)


@dataclass(frozen=True)
class DemoCase:
    number: int
    title: str
    scenario_id: str
    highlights: str

    @property
    def scenario(self) -> Scenario:
        return ALL_SCENARIOS_BY_ID[self.scenario_id]


ALL_SCENARIOS: tuple[Scenario, ...] = (*PHASE5_SCENARIOS, *PHASE6_SCENARIOS, *SCENARIOS)
ALL_SCENARIOS_BY_ID: dict[str, Scenario] = {**{s.scenario_id: s for s in (*PHASE5_SCENARIOS, *PHASE6_SCENARIOS)},
                                            **SCENARIOS_BY_ID}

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
    DemoCase(11, "Recommendation from purchase history", "T06", "the engine's top suggestion (Saffola Oats 1 kg x 7: "
             "cycle quantity from history, within stock) is offered; nothing is added until the retailer accepts"),
    DemoCase(12, "Cross-sell accepted", "T11", "R063 orders Parachute; the cross-sell rule suggests Saffola Oats; the "
             "item is added only after the retailer accepts and states pack and quantity"),
    DemoCase(13, "Declines today, agrees to a callback", "D03", "no order; the callback is recorded in the "
             "retailer's words, inside the calling window, for a person to schedule"),
)
DEMOS_BY_SCENARIO = {d.scenario_id: d for d in DEMOS}
