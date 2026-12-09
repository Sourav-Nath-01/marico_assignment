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
# USD per million tokens, platform.claude.com/docs/en/about-claude/pricing (read 2026-12-09).
# "input" is the base price for uncached input; "write_5m" is a 5-minute cache write (1.25x input);
# "read" is a cache read (0.05x input on Opus 5.5 and Sonnet 5.5, 0.1x on Haiku 5.5).
ANTHROPIC = {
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
    # thinking tokens per request at effort "low" (unmeasured; billed as output when generated, and as
    # input on every later request of the call, because Opus 5.5 keeps earlier thinking in context)
    "chars_per_token": {"conservative": 2.5, "base": 3.0, "optimistic": 3.5},
    "thinking_tokens_per_request": {"conservative": 300, "base": 150, "optimistic": 50},
    # prompt-cache hit ratio k = cache-read tokens / R, where R ("reusable") is the whole input of
    # the previous request, summed over every request of a call after the first (token-weighted).
    # NOT MEASURED. The scripted calls show hits are possible (every request repeats the previous
    # one exactly; at most 5 of 20 lookback positions are appended), but only live
    # usage.cache_read_input_tokens can measure the ratio. Simplifications (D section 5.2): every
    # token not read is billed as a cache write, i.e. a miss is a full rewrite (conservative: the
    # API writes only past the longest cached prefix within the 20-position lookback), and there
    # is no uncached tail after the breakpoint.
    "cache_hit_ratio": {"conservative": 0.80, "base": 0.95, "optimistic": 1.00},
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
    base = llm("base", "claude-opus-5-5")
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
        "llm_input_tokens_per_min_peak_base": starts * 60 * base["input"],
        "llm_output_tokens_per_min_peak_base": starts * 60 * (base["visible_output"] + base["thinking_output"]),
        "llm_input_tokens_per_day_base": a["connected_calls_per_day"] * base["input"],
        "llm_output_tokens_per_day_base": a["connected_calls_per_day"] * (base["visible_output"] + base["thinking_output"]),
    }


def llm_call_tokens(call: dict, cpt: float, thinking: int, hit: float, cached: bool = True,
                    shared_prefix_chars: float = 0) -> dict[str, float]:
    """Billed tokens for one call, by component.

    Input: the measured characters of each request / cpt, plus the thinking of every earlier
    response in the call (request j carries j of them). The scripted requests hold empty
    thinking placeholders, so this term is added here.

    Caching as configured (top-level cache_control, 5-minute TTL): request j can read the whole
    previous request's input from the cache and writes only what is new. With hit ratio h, the
    reads are h x (sum of the previous inputs); everything else is billed at the write price. That
    treats a miss as a full rewrite and assumes no uncached tail after the breakpoint (both
    simplifications; D section 5.2). With cached=False, all input is billed at the base
    price. shared_prefix_chars > 0 models a prefix identical across calls, already cached by an
    earlier call - an optimisation, not the current configuration.
    """
    per_request = [chars / cpt + thinking * j for j, chars in enumerate(call["input_chars_per_request"])]
    total = sum(per_request)
    tokens = {"requests": len(per_request), "input": total, "reusable": sum(per_request[:-1]) + shared_prefix_chars / cpt,
              "visible_output": call["model_generated_chars"] / cpt, "thinking_output": thinking * len(per_request)}
    if cached:
        tokens["cache_read"] = hit * tokens["reusable"]
        tokens["cache_write"] = total - tokens["cache_read"]
        tokens["uncached_input"] = 0.0
    else:
        tokens.update(cache_read=0.0, cache_write=0.0, uncached_input=total)
    return tokens


COMPONENT_PRICE = {"uncached_input": "input", "cache_write": "write_5m", "cache_read": "read",
                   "visible_output": "output", "thinking_output": "output"}


def mean(values: list[float]) -> float:
    return sum(values) / len(values)


def llm(scenario: str, model: str, cached: bool = True, shared_prefix_chars: float = 0,
        hit: float | None = None) -> dict[str, float]:
    """Mean billed tokens and USD per connected call, by component, over the scripted calls."""
    a, prices = ASSUMED, ANTHROPIC[model]
    h = a["cache_hit_ratio"][scenario] if hit is None else hit
    runs = [llm_call_tokens(c, a["chars_per_token"][scenario], a["thinking_tokens_per_request"][scenario], h, cached,
                            shared_prefix_chars) for c in CALLS]
    out = {key: mean([r[key] for r in runs]) for key in runs[0]}
    for key, price in COMPONENT_PRICE.items():
        out["usd_" + key] = out[key] * prices[price] / 1e6
    out["usd"] = sum(out["usd_" + key] for key in COMPONENT_PRICE)
    out["hit_ratio"] = h if cached else 0.0
    out["read_share_of_input"] = out["cache_read"] / out["input"]
    out["input_tokens_per_request"] = mean([r["input"] / r["requests"] for r in runs])
    out["output_tokens_per_request"] = mean([(r["visible_output"] + r["thinking_output"]) / r["requests"] for r in runs])
    return out


def breakeven_hit_ratio(scenario: str, model: str) -> float:
    """Hit ratio below which caching costs more than sending everything uncached:
    write x (T - h R) + read x h R = input x T  =>  h = (write - input) T / ((write - read) R)."""
    t, p = llm(scenario, model, hit=1.0), ANTHROPIC[model]
    return (p["write_5m"] - p["input"]) * t["input"] / ((p["write_5m"] - p["read"]) * t["reusable"])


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


def print_components(scenario: str, model: str = "claude-opus-5-5") -> None:
    p = ANTHROPIC[model]
    c, u = llm(scenario, model), llm(scenario, model, cached=False)
    print(f"  -- {scenario}: {ASSUMED['chars_per_token'][scenario]} characters per token, "
          f"{ASSUMED['thinking_tokens_per_request'][scenario]} thinking tokens per request, cache-hit ratio "
          f"{c['hit_ratio']:.0%} (assumed); {c['requests']:.2f} requests per call")
    print(f"     {'component':16} {'tokens':>9} {'USD/M':>7} {'USD':>8} {'Rs':>7}   | no caching: {'tokens':>9} {'USD':>8} {'Rs':>7}")
    for key, price in COMPONENT_PRICE.items():
        print(f"     {key:16} {c[key]:9,.0f} {p[price]:7.2f} {c['usd_' + key]:8.4f} {c['usd_' + key] * FX_INR_PER_USD:7.2f}"
              f"   |             {u[key]:9,.0f} {u['usd_' + key]:8.4f} {u['usd_' + key] * FX_INR_PER_USD:7.2f}")
    print(f"     {'total':16} {c['input'] + c['visible_output'] + c['thinking_output']:9,.0f} {'':7} {c['usd']:8.4f} "
          f"{c['usd'] * FX_INR_PER_USD:7.2f}   |             {u['input'] + u['visible_output'] + u['thinking_output']:9,.0f} "
          f"{u['usd']:8.4f} {u['usd'] * FX_INR_PER_USD:7.2f}")
    print(f"     input {c['input']:,.0f} tokens, of which reusable {c['reusable']:,.0f} ({c['reusable'] / c['input']:.1%});"
          f" read from cache {c['cache_read']:,.0f} ({c['read_share_of_input']:.1%}); per request: input "
          f"{c['input_tokens_per_request']:,.0f}, output {c['output_tokens_per_request']:,.0f}")


def main() -> None:
    cap = capacity()
    print("== Capacity (B_architecture.md section 2)")
    for key, value in cap.items():
        print(f"  {key:38} {value:,.2f}")
    print(f"\n== LLM cost components per connected call, claude-opus-5-5 (mean over {len(CALLS)} scripted calls; "
          f"Rs {FX_INR_PER_USD} per USD)")
    for scenario in SCENARIOS:
        print_components(scenario)
    print("\n== Base case: cost per call against the cache-hit ratio (claude-opus-5-5)")
    for hit in (1.0, 0.95, 0.9, 0.8, 0.5, 0.0):
        c = llm("base", "claude-opus-5-5", hit=hit)
        print(f"     hit {hit:4.0%}: ${c['usd']:.4f}  Rs {c['usd'] * FX_INR_PER_USD:6.2f}")
    u = llm("base", "claude-opus-5-5", cached=False)
    print(f"     caching off: ${u['usd']:.4f}  Rs {u['usd'] * FX_INR_PER_USD:6.2f}")
    for scenario in SCENARIOS:
        print(f"     break-even hit ratio against caching off, {scenario}: {breakeven_hit_ratio(scenario, 'claude-opus-5-5'):.1%}")
    tools_only = M["tool_definitions_chars"]
    tools_and_system = tools_only + M["system_prompt_chars_last_call"]
    print("\n== LLM per connected call by model (USD; each at its scenario's assumptions)")
    for scenario in SCENARIOS:
        for model in ANTHROPIC:
            c, u = llm(scenario, model), llm(scenario, model, cached=False)
            t, ts = llm(scenario, model, shared_prefix_chars=tools_only), llm(scenario, model, shared_prefix_chars=tools_and_system)
            print(f"  {scenario:12} {model:18} cached ${c['usd']:.4f} (Rs {c['usd'] * FX_INR_PER_USD:5.2f})"
                  f"  caching off ${u['usd']:.4f} (Rs {u['usd'] * FX_INR_PER_USD:5.2f})  shared tools ${t['usd']:.4f}"
                  f"  shared tools+system ${ts['usd']:.4f}  per day ${c['usd'] * ASSUMED['connected_calls_per_day']:,.0f}")
    print("\n== Unit economics (D_business_impact.md; Opus 5.5 as configured, cached; INR)")
    for scenario in SCENARIOS:
        u = unit_economics(scenario)
        print(f"  -- {scenario}")
        for key, value in u.items():
            print(f"     {key:36} {value:,.4f}")
        for model in ("claude-sonnet-5-5", "claude-haiku-5-5"):
            m = unit_economics(scenario, model)
            print(f"     {'per_call with ' + model:36} {m['per_call']:,.4f}  per order {m['per_order']:,.2f}"
                  f"  break-even margin {m['breakeven_margin']:.1%}")
    print("\n  telephony: each Rs 0.10 per billed minute adds Rs", f"{0.10 * ASSUMED['call_seconds'] / 60:.2f}",
          "per connected call (connected minutes only)")


if __name__ == "__main__":
    main()
