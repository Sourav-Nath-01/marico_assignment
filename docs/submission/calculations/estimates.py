"""Every figure in B_architecture.md §2 and D_business_impact.md, recomputed from stated inputs.

    python3 docs/submission/calculations/estimates.py        (standard library only)

Three kinds of input, kept apart:

* MEASURED  - from measured_inputs.json (scripted SIMULATED calls; see measure_scripted_calls.py)
              and from the synthetic dataset (values copied below with their query).
* PUBLISHED - list prices read from the vendors' official pages on the date given.
* ASSUMED   - illustrative values for conservative / base / optimistic scenarios. None is a
              measured Marico figure; the pilot (E_production_roadmap.md) must replace them.

Nothing here is a forecast or a guaranteed result.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

MEASURED = json.loads(Path(__file__).with_name("measured_inputs.json").read_text())
CALLS = MEASURED["calls"]
M = MEASURED["summary"]

# --------------------------------------------------------------------------- published prices
FX_INR_PER_USD = 92.54            # ECB reference rate 2026-12-08 (api.frankfurter.dev, read 2026-12-09)
ANTHROPIC = {                     # USD per million tokens, platform.claude.com/docs/en/about-claude/pricing (read 2026-12-09)
    "claude-opus-5-5":   {"input": 4.00, "write_5m": 5.00, "read": 0.20, "output": 20.00},
    "claude-sonnet-5-5": {"input": 2.00, "write_5m": 2.50, "read": 0.10, "output": 10.00},
    "claude-haiku-5-5":  {"input": 0.10, "write_5m": 0.125, "read": 0.01, "output": 0.50},  # prompts <= 100k tokens
}
SARVAM_STT_INR_PER_MIN = 0.49     # sarvam.ai/api-pricing, pay-as-you-go, real-time (read 2026-12-09); model not named there
SARVAM_TTS_INR_PER_1K = {"bulbul:v3": 3.00, "bulbul:v4-flash": 2.00}   # same page

# --------------------------------------------------------------------------- synthetic dataset (measured on data)
DATASET = {
    "typical_order_value_mean_inr": 6336,      # AVG(retailer_preferences.typical_order_value_inr)
    "cross_sell_offer_share": 0.17,            # 17 of 100 retailers have a validated offer (business_logic.md §9)
    "cross_sell_line_example_inr": 1400,       # T11: Saffola Oats 1 kg x 5 at Rs 280
    "calls_per_outlet_per_day": 0.0727,        # sum(1 / purchase_frequency_days) / 97 contactable retailers
}

SCENARIOS = ("conservative", "base", "optimistic")
ASSUMED = {
    # capacity (B §2.1)
    "connected_calls_per_day": 500_000, "peak_share": 0.40, "peak_hours": 2, "call_seconds": 180,
    "headroom": 1.5, "answer_rate": 0.70, "ring_unanswered_s": 30, "ring_answered_s": 10,
    # tokens: characters per token (the 4.7+ tokenizer yields ~30% more tokens than older ones) and
    # thinking tokens per request at effort "low" (unmeasured; billed as output)
    "chars_per_token": {"conservative": 2.5, "base": 3.0, "optimistic": 3.5},
    "thinking_tokens_per_request": {"conservative": 300, "base": 150, "optimistic": 50},
    # speech
    "stt_billed_minutes": {"conservative": 3.0, "base": 2.0, "optimistic": 1.0},
    "tts_chars": {"conservative": 1200, "base": 800, "optimistic": 800},
    "tts_model": {"conservative": "bulbul:v3", "base": "bulbul:v3", "optimistic": "bulbul:v4-flash"},
    # business (D §2)
    "answer_rate_d": {"conservative": 0.60, "base": 0.70, "optimistic": 0.80},
    "conversion": {"conservative": 0.10, "base": 0.20, "optimistic": 0.30},
    "cross_sell_acceptance": {"conservative": 0.10, "base": 0.20, "optimistic": 0.30},
    "recommendation_uplift": {"conservative": 0.00, "base": 0.02, "optimistic": 0.04},
    "incremental_order_share": {"conservative": 0.05, "base": 0.10, "optimistic": 0.20},
    "escalation_rate": {"conservative": 0.08, "base": 0.05, "optimistic": 0.02},
    "escalation_minutes": 6, "productive_minutes_per_person_day": 315,
    "human_calls_per_day": {"conservative": 100, "base": 80, "optimistic": 60},
}


def capacity() -> dict[str, float]:
    a = ASSUMED
    peak_calls = a["connected_calls_per_day"] * a["peak_share"]
    starts = peak_calls / (a["peak_hours"] * 3600)
    concurrent = starts * a["call_seconds"]
    attempts = starts / a["answer_rate"]                       # = attempts per connection x connections
    unanswered = attempts - starts
    channels = concurrent + unanswered * a["ring_unanswered_s"] + starts * a["ring_answered_s"]
    turns, tools, rows = M["retailer_turns"]["mean"], M["tool_calls"]["mean"], M["db_rows_written"]["mean"]
    utterances = 2 * turns + 1                                  # retailer turns + agent replies + opening line
    persisted = rows + utterances + tools                       # domain rows + transcript rows + tool-audit rows
    events = persisted + 1                                      # one event per persisted record, plus call ended
    h = a["headroom"]
    return {
        "peak_calls": peak_calls, "starts_per_s": starts, "concurrent": concurrent, "concurrent_headroom": concurrent * h,
        "attempts_per_s": attempts, "attempts_per_s_headroom": attempts * h,
        "attempts_per_day": a["connected_calls_per_day"] / a["answer_rate"], "unanswered_per_s": unanswered,
        "channels": channels, "channels_headroom": channels * h,
        "llm_requests_per_s": starts * M["model_requests"]["mean"],
        "llm_requests_per_s_headroom": starts * M["model_requests"]["mean"] * h,
        "stt_streams": concurrent, "tts_requests_per_s": starts * (turns + 1),
        "domain_rows_per_call": rows, "domain_rows_per_s": starts * rows, "domain_rows_per_s_headroom": starts * rows * h,
        "persisted_records_per_call": persisted, "persisted_records_per_s": starts * persisted,
        "events_per_call": events, "events_per_s": starts * events, "events_per_s_headroom": starts * events * h,
        "off_peak_starts_per_s": a["connected_calls_per_day"] * (1 - a["peak_share"]) / (7 * 3600),
        "implied_outlets_on_reorder_cycle": a["connected_calls_per_day"] / DATASET["calls_per_outlet_per_day"],
    }


def llm_call_cost(call: dict, prices: dict, cpt: float, thinking: int, cached: bool = True,
                  shared_prefix_chars: float = 0) -> tuple[float, dict]:
    """USD for one call. Automatic prompt caching as configured (top-level cache_control): the first
    request writes its input; each later request reads the previous request's input and writes only
    the new part. shared_prefix_chars > 0 models a prefix that is identical across calls and already
    cached by an earlier call (read, not written) - an optimisation, not the current configuration."""
    tokens = [c / cpt for c in call["input_chars_per_request"]]
    output = call["model_output_chars"] / cpt + thinking * len(tokens)
    if cached:
        shared = shared_prefix_chars / cpt
        write = tokens[0] - shared + sum(tokens[i] - tokens[i - 1] for i in range(1, len(tokens)))
        read = shared + sum(tokens[:-1])
        usd = (write * prices["write_5m"] + read * prices["read"] + output * prices["output"]) / 1e6
        return usd, {"write": write, "read": read, "output": output, "requests": len(tokens)}
    usd = (sum(tokens) * prices["input"] + output * prices["output"]) / 1e6
    return usd, {"uncached": sum(tokens), "output": output, "requests": len(tokens)}


def mean(values: list[float]) -> float:
    return sum(values) / len(values)


def llm(scenario: str, model: str, cached: bool = True, shared_prefix_chars: float = 0) -> dict[str, float]:
    a = ASSUMED
    runs = [llm_call_cost(c, ANTHROPIC[model], a["chars_per_token"][scenario], a["thinking_tokens_per_request"][scenario],
                          cached, shared_prefix_chars) for c in CALLS]
    out = {"usd": mean([r[0] for r in runs])}
    for key in runs[0][1]:
        out[key] = mean([r[1][key] for r in runs])
    out["input_tokens_per_request"] = mean([sum(c["input_chars_per_request"]) / len(c["input_chars_per_request"])
                                            for c in CALLS]) / a["chars_per_token"][scenario]
    out["output_tokens_per_request"] = out["output"] / out["requests"]
    return out


def unit_economics(scenario: str, model: str = "claude-opus-5-5") -> dict[str, float]:
    a, d = ASSUMED, DATASET
    llm_inr = llm(scenario, model)["usd"] * FX_INR_PER_USD
    stt = a["stt_billed_minutes"][scenario] * SARVAM_STT_INR_PER_MIN
    tts = a["tts_chars"][scenario] / 1000 * SARVAM_TTS_INR_PER_1K[a["tts_model"][scenario]]
    per_call = llm_inr + stt + tts
    c = a["conversion"][scenario]
    xs = d["cross_sell_offer_share"] * a["cross_sell_acceptance"][scenario] * d["cross_sell_line_example_inr"]
    rec = a["recommendation_uplift"][scenario] * d["typical_order_value_mean_inr"]
    aov = d["typical_order_value_mean_inr"] + rec + xs
    i = a["incremental_order_share"][scenario]
    incremental_per_order = i * aov + (1 - i) * (rec + xs)
    incremental_per_call = c * incremental_per_order
    calls = a["connected_calls_per_day"]
    e = a["escalation_rate"][scenario]
    escalation_days = calls * e * a["escalation_minutes"] / a["productive_minutes_per_person_day"]
    replaced_days = calls / a["human_calls_per_day"][scenario]
    return {
        "llm": llm_inr, "stt": stt, "tts": tts, "per_call": per_call, "per_order": per_call / c,
        "aov": aov, "xs_per_order": xs, "rec_per_order": rec, "orders_per_day": calls * c,
        "attempts_per_day": calls / a["answer_rate_d"][scenario],
        "reach_3_attempts": 1 - (1 - a["answer_rate_d"][scenario]) ** 3,
        "gov_per_day": calls * c * aov, "incremental_per_order": incremental_per_order,
        "incremental_per_call": incremental_per_call, "incremental_per_day": incremental_per_call * calls,
        "breakeven_margin": per_call / incremental_per_call,
        "llm_per_day": llm_inr * calls, "known_cost_per_day": per_call * calls,
        "escalation_person_days": escalation_days, "replaced_person_days": replaced_days,
        "net_person_days": replaced_days - escalation_days,
        "manual_effort_reduction": (replaced_days - escalation_days) / replaced_days,
        "escalation_minutes_per_call": e * a["escalation_minutes"],
        "breakeven_telecaller_inr_per_day": per_call * a["human_calls_per_day"][scenario],
        "listings_per_100_orders": 100 * d["cross_sell_offer_share"] * a["cross_sell_acceptance"][scenario],
        "listings_per_day": calls * c * d["cross_sell_offer_share"] * a["cross_sell_acceptance"][scenario],
    }


def main() -> None:
    cap = capacity()
    print("== Capacity (B_architecture.md section 2)")
    for key, value in cap.items():
        print(f"  {key:34} {value:,.2f}")
    tools_only = M["tool_definitions_chars"]
    tools_and_system = tools_only + M["system_prompt_chars_last_call"]
    print("\n== LLM per connected call (mean over the scripted calls; USD; Rs at", FX_INR_PER_USD, ")")
    for scenario in SCENARIOS:
        for model in ANTHROPIC:
            c, u = llm(scenario, model), llm(scenario, model, cached=False)
            t, ts = llm(scenario, model, shared_prefix_chars=tools_only), llm(scenario, model, shared_prefix_chars=tools_and_system)
            print(f"  {scenario:12} {model:18} cached ${c['usd']:.4f} (Rs {c['usd'] * FX_INR_PER_USD:5.2f})"
                  f"  uncached ${u['usd']:.4f}  shared tools ${t['usd']:.4f}  shared tools+system ${ts['usd']:.4f}"
                  f"  per day ${c['usd'] * ASSUMED['connected_calls_per_day']:,.0f}")
        c = llm(scenario, "claude-opus-5-5")
        print(f"  {'':12} tokens: input/request {c['input_tokens_per_request']:,.0f}  output/request "
              f"{c['output_tokens_per_request']:,.0f} (thinking {ASSUMED['thinking_tokens_per_request'][scenario]})  per call:"
              f" write {c['write']:,.0f} read {c['read']:,.0f} output {c['output']:,.0f}")
    print("\n== Unit economics (D_business_impact.md; Opus 5.5 as configured, cached; INR)")
    for scenario in SCENARIOS:
        u = unit_economics(scenario)
        print(f"  -- {scenario}")
        for key, value in u.items():
            print(f"     {key:36} {value:,.4f}")
        for model in ("claude-sonnet-5-5", "claude-haiku-5-5"):
            m = unit_economics(scenario, model)
            print(f"     {'per_call with ' + model:36} {m['per_call']:,.4f}  per order {m['per_order']:,.2f}")
    print("\n  telephony: each Rs 0.10 per billed minute adds Rs", f"{0.10 * ASSUMED['call_seconds'] / 60:.2f}",
          "per connected call (connected minutes only)")


if __name__ == "__main__":
    main()
