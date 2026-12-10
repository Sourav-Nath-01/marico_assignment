# Deliverable D: Business impact assessment

> **Every number in this document is an estimate. None is a measured business result, and none is a Marico figure.**
>
> * Only six live test calls have been made (2026-12-10, `../voice_architecture.md` §9c), far too few to measure a rate. Answer, conversion, acceptance, uplift, escalation and prompt-cache hit rates are **assumptions** for a pilot to measure. Token counts are estimated from **simulated** (scripted) requests.
> * Retailer values come from the **synthetic** challenge dataset, not from Marico's books.
> * Unit prices are published list prices with the date they were read. Where no source exists, the item is left as a **parameter**.
> * No saving or revenue gain is guaranteed.

**Reproducing the figures.** Every number below is printed by one script:

```
python3 docs/submission/calculations/estimates.py
```

It uses the standard library only. It reads `calculations/measured_inputs.json`, the per-call measurements of the prototype's scripted calls, which `calculations/measure_scripted_calls.py` regenerates (measured 2026-12-09). Inputs are grouped in the script as MEASURED, PUBLISHED or ASSUMED, so any assumption can be changed and the tables recomputed.

---

## 1. Inputs

### 1.1 From the synthetic dataset (measured on the data, not on calls)

| Input | Value |
|---|---|
| Retailers | 100. 97 are contactable; 3 are do-not-call (R001, R025, R082) |
| Typical order value (`typical_order_value_inr`) | mean ₹6,336, median ₹5,946, range ₹1,212–₹17,615 |
| Purchase frequency | mean 17.8 days, median 16, range 4–33 |
| Implied calls per outlet per day, at one call per purchase cycle | Σ(1/frequency) ÷ 97 = **0.0727** |
| Retailers with a valid cross-sell offer after rule validation | **17 of 100** (`business_logic.md` §9) |
| Calling windows | 17:00–19:00: 40; 12:00–14:00: 29; 15:00–17:00: 19; 10:00–12:00: 12 |
| Preferred language | Hindi 30; Tamil 15; Gujarati, Marathi, Telugu 10 each; Kannada, Malayalam, Bengali, Odia, Assamese 5 each; **English 0** |

### 1.2 Measured in the prototype (SIMULATED: scripted model responses through the real orchestrator)

| Input, per call | Mean | Range |
|---|---|---|
| Model requests | 12.63 | 3–21 |
| Input characters per request | 27,818 | 21,229–44,921 |
| Input characters per call | 351,440, of which about 258,000 are the system prompt and tool definitions re-sent with every request | 65,652–678,822 |
| Model-generated characters: reply text, tool names and tool inputs | 1,186 | 181–2,254 |
| Characters the agent speaks | 803 | 209–1,724 |
| Example cross-sell line | T11: Saffola Oats 1 kg × 5 at ₹280 = **₹1,400** | — |

**Prompt-cache preconditions, checked on every request pair of the 30 calls:**

| Check | Result |
|---|---|
| Consecutive request pairs | 349 |
| Pairs where the next request does not repeat the previous one exactly (same system prompt, same tools, earlier messages unchanged) | **0** |
| Most cache-lookback positions appended between two requests | **5**, against the API's limit of 20 |

These results show that a cache hit on the previous request is *possible* on every request. They do not measure how often hits happen; only the `usage` fields of live responses can (§5.2). The 5 positions come from the scripted responses. A live response could contain more thinking, text and tool-call blocks, and nothing in the code limits how many.

The earlier draft used 2,526 output characters per call. That count was the JSON of the reply blocks, including wrappers and the scripts' thinking placeholders, so it overstated what the model generates.

These are properties of the prototype's code and scripts: how many requests it makes and how much text it sends. They are **not** proof of what a live model would use. A live model may take more or fewer tool rounds, and real token counts depend on the tokenizer (§5.2).

### 1.3 Published prices and identifiers

| Item | Identifier | Price | Source |
|---|---|---|---|
| Claude Opus 5.5, **the configured default** | `claude-opus-5-5` (`backend/app/agent/settings.py`) | Per million tokens: $4.00 uncached input; $5.00 5-minute cache write (1.25×); $0.20 cache read (0.05×); $20.00 output, thinking included | Anthropic pricing page, platform.claude.com/docs/en/about-claude/pricing, read 2026-12-09 |
| Claude Sonnet 5.5 | `claude-sonnet-5-5` | $2.00 / $2.50 / $0.10 (0.05×) / $10.00 | same |
| Claude Haiku 5.5 | `claude-haiku-5-5` | $0.10 / $0.125 / $0.01 (0.1×) / $0.50 for prompts up to 100,000 tokens (the prototype's largest request is about 24,000 in the conservative case) | same |
| Sarvam speech-to-text | configured `saaras:v4` | ₹0.49 per minute, pay-as-you-go first tier (volume tiers ₹0.45 / ₹0.41 / ₹0.38). The pricing page does not name the model. | sarvam.ai/api-pricing, read 2026-12-09 |
| Sarvam text-to-speech | configured `bulbul:v3`; alternative `bulbul:v4-flash` | ₹3.00 (v3) / ₹2.00 (v4 Flash) per 1,000 characters, first tier | same |
| Exchange rate | — | **₹92.54 per US$** | ECB reference rate for 2026-12-08, via api.frankfurter.dev, read 2026-12-09 |

**Model ID check.** The configured ID `claude-opus-5-5` is a current model on Anthropic's model list, and the price above is the one listed for that ID. Thinking is always on for this model; the prototype sets `effort: low`.

**How caching is configured.**
* **On by default.** `MARICO_AGENT_PROMPT_CACHING` defaults to 1 (`backend/app/agent/settings.py`). Setting it to 0 turns caching off.
* **Automatic caching.** When caching is on, every request carries the top-level field `cache_control: {"type": "ephemeral"}` (`backend/app/agent/anthropic_provider.py`). The code sets no explicit breakpoints.
  * The API places one breakpoint on the last block of the request that can carry one, so the breakpoint moves forward as the call grows.
  * If the last block cannot carry a breakpoint, the API walks back to the nearest block that can.
* **Lifetime.** The default lifetime of a cache entry (its TTL) is 5 minutes.
* **Minimum size.** Opus 5.5 caches prefixes of 512 tokens or more, and every request here is far above that.

This is what the code sends. Six live calls on 2026-12-10 showed the cache in use: 92.0% of all input was read from the cache over 75 requests (`../voice_architecture.md` §9c). That is the share defined in the next paragraph, not k, and six calls do not measure it.

**Parameters with no price source here.** These are left as symbols, never filled in with invented values:

| Symbol | Meaning |
|---|---|
| T | telephony, ₹ per billed minute |
| I | infrastructure, ₹ per connected call (platform cost ÷ calls) |
| H | loaded cost of a human agent, ₹ per minute |
| m | Marico's contribution margin on incremental order value |

Enterprise contracts may differ from list prices.

---

## 2. Scenarios (assumptions)

| Parameter | Conservative | Base | Optimistic | Status |
|---|---|---|---|---|
| Connected calls per day (N) | 500,000 | 500,000 | 500,000 | the brief's scale target (`B_architecture.md` A1) |
| Answer rate per attempt (a) | 60% | 70% | 80% | assumption |
| Attempts per outlet per day | 3 | 3 | 3 | policy assumption |
| Conversion: confirmed orders per connected call (c) | 10% | 20% | 30% | **assumption; no measured rate exists** |
| Share of agent orders that would not otherwise happen (i) | 5% | 10% | 20% | assumption; the most important unknown |
| Recommendation uplift on order value (u) | 0% | 2% | 4% | assumption; the least supported input |
| Cross-sell acceptance when offered (x) | 10% | 20% | 30% | assumption |
| Escalation rate per connected call (e) | 8% | 5% | 2% | assumption |
| Human handling time per escalation (h) | 6 min | 6 min | 6 min | assumption |
| Connected calls per human telecaller per day (P) | 100 | 80 | 60 | assumption; the comparison baseline |
| Productive minutes per person-day | 315 | 315 | 315 | assumption: 7 h × 75% |
| Characters per token | 2.5 | 3.0 | 3.5 | assumption. Claude 4.7 and later use a tokenizer that produces more tokens for the same text, so these are lower than the 3.0–4.0 used in the earlier draft. |
| Thinking tokens per model request (effort `low`) | 300 | 150 | 50 | assumption; unmeasured. Billed as output when generated, and as input on every later request of the call, because Opus 5.5 keeps earlier thinking in context. |
| Prompt-cache hit ratio (k): cache-read tokens ÷ reusable input R, where R is the full input of the previous request, summed over every request of a call after the first (exact definition in §5.2) | 80% | 95% | 100% | **assumption; not measured on any live response**. The script treats every miss as a full rewrite, which is a conservative simplification (§5.2). |
| Billed speech-to-text minutes per call | 3 (whole call streamed) | 2 | 1 (retailer speech only) | assumption |
| Agent speech per call; voice | 1,200 characters; Bulbul v3 | 800; Bulbul v3 | 800; Bulbul v4 Flash | measured mean 803, rounded |

All scenarios assume a **three-minute connected call** (`B_architecture.md` A3).

---

## 3. Reach, contact rate and engagement

```
contact rate                     = connected calls ÷ dial attempts = a
dial attempts per day            = N ÷ a
outlets reached within 3 tries   = 1 − (1 − a)³
outlets on a reorder cycle       = N ÷ calls per outlet per day
```

| | Conservative | Base | Optimistic |
|---|---|---|---|
| Dial attempts per day | 833,000 | 714,000 | 625,000 |
| Outlets reached within 3 attempts | 93.6% | 97.3% | 99.2% |

* **Outlets served.** At the dataset's cadence of one call per purchase cycle (0.0727 calls per outlet per day), 5 lakh connected calls a day correspond to about **6.9 million outlets** on a reorder cycle. At a weekly cadence (0.143) it is about 3.5 million. This is arithmetic on the synthetic cadence, not a statement about Marico's outlet count. With fewer outlets, each would simply be called more often, or fewer calls would be needed.
* **Engagement is measured, not assumed.** The call record already stores these outcomes for every call:
  * identity confirmed or wrong party;
  * permission granted or declined;
  * recommendation accepted or declined (`record_offer_response`);
  * callback requested, with its time;
  * do-not-call requested.

  The pilot reports each as a rate per connected call.
* **Calling windows.** 40% of the synthetic retailers ask to be called between 17:00 and 19:00, so coverage is bounded by peak capacity, not daily capacity (`B_architecture.md` §2.2).
* **Language limits coverage today.**
  * Order read-back and confirmation work in English, Hindi and Hinglish only.
  * Only **30%** of the synthetic retailers prefer Hindi, and none prefer English.
  * Until each regional language is built and tested, the addressable share is the Hindi-preferring retailers, plus others willing to continue in Hindi or English. That share must be measured, not assumed.
  * Tamil (15%) and Gujarati, Marathi and Telugu (10% each) are the next largest groups (`E_production_roadmap.md`, cross-cutting work).

---

## 4. Orders, order value, incremental revenue and assortment

### 4.1 Formulas

```
orders per day            = N × c
AOV_agent                 = AOV_base × (1 + u) + s × x × V_xs
gross order value (GOV)   = orders × AOV_agent
incremental GOV per order = i × AOV_agent + (1 − i) × (u × AOV_base + s × x × V_xs)
incremental GOV per call  = c × incremental GOV per order
```

| Symbol | Meaning |
|---|---|
| AOV_base | typical order value, ₹6,336 (synthetic mean) |
| s | share of retailers with a valid cross-sell offer (17%) |
| V_xs | cross-sell line value (₹1,400, the T11 example) |

The incremental formula counts the whole order only for the share *i* that would not have happened without the call (for example, an overdue retailer nobody else contacted). For every other order, only the recommendation uplift and the accepted cross-sell line count.

### 4.2 Results (estimates)

| | Conservative | Base | Optimistic |
|---|---|---|---|
| Confirmed orders per day | 50,000 | 100,000 | 150,000 |
| Cross-sell value per order: 0.17 × x × ₹1,400 | ₹23.80 | ₹47.60 | ₹71.40 |
| Recommendation uplift per order: u × ₹6,336 | ₹0 | ₹126.72 | ₹253.44 |
| AOV_agent | ₹6,360 | ₹6,510 | ₹6,661 |
| GOV through the channel per day | ₹31.8 crore | ₹65.1 crore | ₹99.9 crore |
| **Incremental GOV per connected call** | **₹34.06** | **₹161.58** | **₹477.61** |
| Incremental GOV per day | ₹1.70 crore | ₹8.08 crore | ₹23.88 crore |

**Gross order value is not incremental revenue,** and incremental GOV is not profit. Prices are distributor billing prices, not Marico's net realisation. Even the incremental share needs a controlled measurement. The roadmap sets up a randomised holdout group of outlets in E2, and the E3 pilot measures against it (`E_production_roadmap.md`):

```
incremental value per outlet = (orders × AOV)_treated − (orders × AOV)_holdout
```

### 4.3 What the demo shows about order value

* **Recommendation (D01, D02, T06).** The engine ranks R039's overdue SKUs by pressure. Saffola Oats 1 kg was last ordered on 7 October, 14 pieces, at an average of 17 a month. The suggestion is 7 pieces, because `ceil(17 × 11 / 30) = 7` for an 11-day cycle. The agent quotes the dates and quantities from the tool result, and a test fails the demo if the quoted figures differ from the data.
* **Cross-sell (T11).** The cross-sell rule adds a ₹1,400 line to a ₹2,112 Parachute order, an increase of 66% on that order. This is one scripted example, not an average.

### 4.4 Assortment penetration

```
penetration(product)         = outlets with the product in their history ÷ outlets
new listings per 100 orders  = s × x × 100
```

**Today, in the synthetic data:**

* Every outlet's history holds 10 of the 20 SKUs and 2–5 of the 5 brands.
* Product penetration ranges from 92% (Parachute Coconut Oil) to 43% (Saffola Honey). Saffola Oats is at 81%.

**Effect of the cross-sell rules:**

* After validation, 17 outlets have an offer: 6 for the Parachute 500 ml trade-up, 3 for Saffola Oats and 8 for Livon or Set Wet.
* At x = 10% / 20% / 30%, that is **1.7 / 3.4 / 5.1 new product listings per 100 orders**. For example, Saffola Oats would move from 81% by 0.3 / 0.6 / 0.9 percentage points in a full cycle.
* This is **not** a daily rate that adds up. Once an outlet accepts, it is no longer eligible for that offer, so the pool shrinks with each cycle.

**Limits:**

* The effect is small because the rules are deliberately strict: they never offer a product already in the history, or one that is out of stock.
* The history is a 10-SKU summary, not a ledger. A product missing from it may still be stocked, so measured penetration needs distributor invoice data (roadmap E2).
* Wider rules (for example category gaps, or regional best-sellers) or a learned model (`E_ai_ml_strategy.md` A) would raise the opportunity count. Neither is built, and both would need validation first.

---

## 5. Cost per connected call and per order

### 5.1 Components

| Component | Formula | Basis |
|---|---|---|
| LLM inference | (uncached input × input price + cache writes × write price + cache reads × read price + output × output price) × FX | published prices; measured requests and characters; assumed characters per token, thinking tokens and cache-hit ratio |
| Speech-to-text | billed minutes × ₹0.49 | published price; assumed minutes |
| Text-to-speech | spoken characters ÷ 1,000 × ₹3.00 (v3) or ₹2.00 (v4 Flash) | published price; measured characters |
| Telephony | 3 × T per connected call (connected minutes only; add ringing if the contract bills it) | **parameter T** |
| Infrastructure | I | **parameter I** |
| Human escalation | e × h × H | **parameter H** |

### 5.2 Tokens and LLM cost per call

**Method**, applied to each of the 30 scripted calls and then averaged:

```
input tokens of request j   = measured characters of request j ÷ characters per token
                              + j × thinking tokens per request   (earlier thinking stays in context)
total input  T              = sum over the call's requests
reusable     R              = sum of all requests' input except the last one
cache reads                 = k × R                          billed at the read price
cache writes                = T − k × R                      billed at the write price
uncached input              = 0                              (simplification; see "Trailing tokens")
output                      = model-generated characters ÷ characters per token
                              + requests × thinking tokens   billed at the output price
```

**What k measures.** Take one call with requests 1 … n, and let P_j be the total input of request j: every input token it sends, whether read from the cache, written to it, or neither.
* At best, request j (j ≥ 2) reads all of P_(j−1) from the cache.
* k is the share of that reusable input actually read, summed over the call and weighted by tokens:

```
k = Σ (j = 2 … n) cache-read tokens of request j  ÷  Σ (j = 2 … n) P_(j−1)
  = cache reads ÷ R
```

* **The denominator is R**, the input of every request except the last, the same R as in the method above. In the script it is `reusable = sum(per_request[:-1])`, and `cache_read = hit × reusable` (`llm_call_tokens` in `estimates.py`).
* **The first request of a call** has no earlier request to read, so it is outside the numerator and is always written in full. The §6 variants are the one exception: they add a prefix shared across calls to R for the first request.
* **k is not the share of requests that hit.** A partial hit counts by its tokens.
* **k is not the share of all input read from the cache.** That share is k × R ÷ T (85.6% in the base case). It is always lower, because a call's first request and each request's new tokens cannot be read.
* **k = 100%** means every request read the whole of the previous request's input. That is the most caching within one call can achieve.
* **80%, 95% and 100% are assumptions.** Six live calls are too few to measure k, so none of them is a measured value.

**How the script simplifies the caching.** The scripted calls meet the conditions for hits on every request (§1.2), but how often hits actually happen is the assumption *k*. Request j can read request j − 1 from the cache and writes only what is new. The script makes three simplifications.

* **Trailing tokens.**
  * *The billing rule.* Input after a request's last cache breakpoint is not cached. It is billed at the normal input price, $4.00 per million, not the $5.00 write price, and is reported as `input_tokens`.
  * *What the script assumes.* The breakpoint sits at the very end of every request. It therefore bills all input that is not read as a cache write, and the uncached-input line below is 0.
  * *Where a tail could arise.* The first request of each retailer turn ends with the `role: "system"` state note, a few hundred characters long. Whether the automatic breakpoint can sit on that block has not been confirmed. If it cannot, the note is billed at $4.00 in that request.
  * *Why that raises the total.* The note was not cached, so the next request writes it at $5.00 instead of reading it at $0.20. Per million tail tokens, that is $1.00 less in the request that sends them and about k × $4.80 more in the next. Over a call, a tail therefore slightly **raises** the cost; only in a call's last request is it purely cheaper.
  * *Live measurement.* A k measured as defined above already includes this second effect, because the next request does not read the tail.
* **Misses.**
  * *What the script assumes.* Every input token not read is written at $5.00 (cache writes = T − k × R). If k is read as the share of requests that find the previous request's cache entry, that treats every miss as a complete rewrite of the prefix.
  * *Why that is conservative.* A request is billed for writing only what comes after the longest cached prefix it finds. Automatic caching looks back up to 20 block positions from the breakpoint for an earlier entry. A run of consecutive tool calls counts as one position, and so does a run of consecutive tool results. So if the latest entry is missing but an earlier entry from the same call is still cached within that window, the request reads up to that entry and writes only the rest.
  * *Live measurement.* A live k counts such partial hits by their tokens.
* **Five-minute TTL.**
  * *How long an entry lives.* A cache read restarts the entry's 5-minute lifetime at no extra cost. The lifetime is counted from the start of the request that reads or writes the entry.
  * *Within a turn.* Each request starts as soon as the previous response arrives. One request is bounded by a 30-second timeout and at most 2 retries, so the gap stays far below 5 minutes.
  * *Between turns.* The gap is the time to play the reply plus the retailer's answer. If more than 5 minutes pass between the starts of two consecutive requests, the call's entries expire. The next request then writes its whole input again, and all of it counts as a miss in k.
  * *The console today.* The browser console has no silence timeout. A call waits indefinitely for the next recorded utterance, and the backend evicts an idle call only after 30 minutes (`idle_timeout_seconds` in `backend/app/api/calls.py`). A demo call can therefore resume after its cache has expired.
  * *Production.* Telephony would need a silence timeout of well under 5 minutes that prompts the retailer, then ends the call or offers a callback. None is built. If long pauses turn out to be common, the 1-hour TTL is the alternative; its write price is 2× the input price.

**Components per connected call, Opus 5.5 (`claude-opus-5-5`), at ₹92.54 per US$.** These are estimates. Request sizes are SIMULATED (the scripted calls). Characters per token, thinking tokens and k are ASSUMED.

| Component | Price per M tokens | Conservative: tokens | USD | ₹ | Base: tokens | USD | ₹ | Optimistic: tokens | USD | ₹ |
|---|---|---|---|---|---|---|---|---|---|---|
| Uncached input (tail after the breakpoint; the script assumes none) | $4.00 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| Cache writes | $5.00 | 46,544 | 0.2327 | 21.54 | 18,657 | 0.0933 | 8.63 | 10,070 | 0.0503 | 4.66 |
| Cache reads | $0.20 | 119,082 | 0.0238 | 2.20 | 111,014 | 0.0222 | 2.05 | 94,517 | 0.0189 | 1.75 |
| Visible output | $20.00 | 474 | 0.0095 | 0.88 | 395 | 0.0079 | 0.73 | 339 | 0.0068 | 0.63 |
| Thinking output | $20.00 | 3,790 | 0.0758 | 7.01 | 1,895 | 0.0379 | 3.51 | 632 | 0.0126 | 1.17 |
| **Total** | | 169,890 | **0.3418** | **31.63** | 131,962 | **0.1613** | **14.93** | 105,557 | **0.0887** | **8.20** |

| Per connected call | Conservative | Base | Optimistic |
|---|---|---|---|
| Assumptions: characters per token; thinking per request; cache-hit ratio k | 2.5; 300; 80% | 3.0; 150; 95% | 3.5; 50; 100% |
| Total input tokens (T) | 165,626 | 129,672 | 104,586 |
| Reusable share of input (R ÷ T) | 89.9% | 90.1% | 90.4% |
| **Share of input billed as cache reads (k × R ÷ T)** | **71.9%** | **85.6%** | **90.4%** |
| Input tokens per request; output tokens per request | 12,526; 336 | 9,857; 180 | 7,992; 76 |
| **Same tokens with caching off** (all input at $4.00) | $0.748 (₹69.20) | $0.565 (₹52.24) | $0.438 (₹40.51) |

**Why the base case is not ₹43 or more.** About 117,000–130,000 input tokens at the $4.00 input price would cost ₹43–48 a call. In this estimate, 85.6% of them are billed as cache reads at $0.20, which is 0.05× the input price. The other 14.4% are billed as cache writes at $5.00. The low figure is therefore a consequence of the assumed cache-hit ratio, and it is only as good as that assumption.

**Corrections to the earlier figure.** The earlier draft gave ₹12.15 for the base case. Its arithmetic was right, but it had three faults:

| Step | Base LLM cost per call |
|---|---|
| Earlier draft: every request hit the cache (k = 100% in all three scenarios, never stated as an assumption); earlier thinking not counted as input; output measured as JSON | ₹12.15 |
| Count earlier thinking as input on later requests | ₹13.16 |
| Count only model-generated output (reply text and tool calls), not JSON wrappers and placeholders | ₹12.33 |
| Make the hit ratio an explicit assumption: base k = 95% | **₹14.93** |

**Sensitivity to the cache-hit ratio** (base case, Opus 5.5):

| k | 100% | 95% | 90% | 80% | 50% | 0% | Caching off |
|---|---|---|---|---|---|---|---|
| ₹ per call | 12.33 | 14.93 | 17.52 | 22.71 | 38.28 | 64.24 | 52.24 |

* Each percentage point of hit ratio is worth about ₹0.52 a call, or ₹2.6 lakh a day at 5 lakh calls.
* Below k ≈ 23%, caching costs more than turning it off, because misses pay the 1.25× write price on everything. Break-even: k = (write − input) × T ÷ ((write − read) × R).
* **Measuring the hit ratio live.**
  * Use the `usage` fields of each response.
  * The total input of a request is `input_tokens` + `cache_creation_input_tokens` + `cache_read_input_tokens`.
  * For a call, or for a day of calls, k = Σ `cache_read_input_tokens` over every request after the first in its call ÷ Σ total input of the request before it.
  * Sum before dividing. An average of per-request ratios would weight a short early request as much as a long late one, and would not match the script.
* **Replacing the other assumptions.** In stage E1, the recorded request snapshots also go through Anthropic's token-counting endpoint, which counts input tokens without running the model. Together with the live `usage` fields, they replace the characters-per-token, thinking and hit-ratio assumptions.

**By model** (cached, at each scenario's assumptions):

| Model | Conservative | Base | Optimistic |
|---|---|---|---|
| **Opus 5.5, cached (as configured; k assumed)** | **$0.342 (₹31.63)** | **$0.161 (₹14.93)** | **$0.089 (₹8.20)** |
| Opus 5.5, caching off (`MARICO_AGENT_PROMPT_CACHING=0`) | $0.748 (₹69.20) | $0.565 (₹52.24) | $0.438 (₹40.51) |
| Sonnet 5.5, cached | $0.171 (₹15.82) | $0.081 (₹7.46) | $0.044 (₹4.10) |
| Haiku 5.5, cached | $0.009 (₹0.85) | $0.005 (₹0.42) | $0.003 (₹0.25) |

Sonnet and Haiku are shown for **price only**. Neither has been evaluated on this task, so neither is assumed to give the same quality (§6).

### 5.3 Cost per connected call and per confirmed order

Components with a price source: the LLM (Opus 5.5, cached), speech-to-text and text-to-speech.

| | Conservative | Base | Optimistic |
|---|---|---|---|
| LLM | ₹31.63 | ₹14.93 | ₹8.20 |
| Speech-to-text | ₹1.47 | ₹0.98 | ₹0.49 |
| Text-to-speech | ₹3.60 | ₹2.40 | ₹1.60 |
| **Priced cost per connected call** | **₹36.70** | **₹18.31** | **₹10.29** |
| **Per confirmed order** (÷ c) | **₹367.0** (c = 10%) | **₹91.5** (c = 20%) | **₹34.3** (c = 30%) |
| As a share of AOV_agent | 5.8% | 1.4% | 0.5% |
| Same, with Sonnet 5.5: per call / per order | ₹20.89 / ₹208.9 | ₹10.84 / ₹54.2 | ₹6.19 / ₹20.6 |

Add the parameterised components to each connected call:

* **Telephony:** + 3 × T. That is ₹0.30 for every ₹0.10 per minute.
* **Human escalation:** + e × 6 × H. For every ₹1 per minute of human cost, that is ₹0.48 / ₹0.30 / ₹0.12.
* **Infrastructure:** + I.

Divide by c for the cost per order.

### 5.4 What the Opus cost means at 5 lakh calls a day

| LLM bill per day, 500,000 connected calls | Conservative | Base | Optimistic |
|---|---|---|---|
| Opus 5.5 (configured), cached | $170,900 (₹1.58 crore) | $80,600 (₹74.6 lakh) | $44,300 (₹41.0 lakh) |
| Opus 5.5, caching off | $373,900 | $282,200 | $218,900 |
| Sonnet 5.5, cached | $85,500 | $40,300 | $22,200 |
| Haiku 5.5, cached | $4,570 | $2,290 | $1,350 |

* In the base case, the Opus bill is about **$29 million a year** (365 days), or about ₹272 crore.
* The model is about 82% of the base priced cost per call. The reason is the design, not the model price alone: 12.63 requests per call, each re-sending the growing history and a 20,000-character prefix.
* Caching is worth about $200,000 a day in the base case, at the assumed 95% hit ratio, so it needs a standing check in production, not a one-time look. A change to prompt assembly that breaks the prefix would raise the bill without any error.
* Opus was chosen for the prototype because order capture has to be right before it is cheap. At this scale, it is a starting point for evaluation, not a production choice. A difference of ₹1 per call is ₹5 lakh a day.

---

## 6. Cost-optimisation strategy

Each lever is a hypothesis until the evaluation shows quality holds. The order of work:

1. **Build the evaluation first.** Use the 31 scripted scenarios plus consented, corrected pilot transcripts. Measure order accuracy (lines, quantities, totals against the confirmed record), policy violations (do-not-call, unsupported claims, confirmation without consent), task completion, turns, latency and cost. No cheaper option goes live without passing it.
2. **Benchmark cheaper models** on that evaluation: Sonnet 5.5 and Haiku 5.5 against Opus 5.5, each at more than one effort level. The price tables above show what each would save *if* it passes. They say nothing about whether it will.
3. **Route by difficulty.** Use a small model for simple, high-volume turns: identity, permission, "call me later", a plain reorder of the recommended quantity. Route complex or sensitive turns to a stronger model: complaints, disputes, negotiation, code-mixed or low-confidence speech, and anything near confirmation. The state machine already knows the call state, so a router has the signal it needs. Switching models in the middle of a call has its own constraints, because earlier thinking blocks belong to the model that wrote them. The simplest design therefore picks one model per call from the retailer's context and the call type, and adds mid-call routing only if the evaluation shows it pays.
4. **Keep facts deterministic.** Prices, stock, quantities, totals, eligibility, validation and confirmation already come from code. Pre-computing the retailer's context and recommendations before dialling removes tool rounds whose only job is to fetch them. Fewer requests per call cut cost and latency in proportion.
5. **Caching and context.**
   * **Share the static prefix across calls.** Today the system prompt names the retailer in its first lines, so only the tool definitions are identical across calls. With an explicit cache breakpoint after the tools, the base Opus cost falls from $0.161 to $0.141 per call. Moving the retailer lines after the static instructions as well gives $0.130. Both are estimates from the same script, at the same assumed 95% hit ratio. The script also applies k to the shared prefix on each call's first request.
   * **Watch the hit ratio.** Measure it on every request from the `usage` fields (§5.2) and alert when it drops. In the base case each percentage point is worth about ₹2.6 lakh a day.
   * **Keep the cache warm through pauses.** Add a silence timeout to the telephony flow, which today's browser console lacks, so a call does not sit idle past the 5-minute TTL. Measure how often gaps between requests exceed 5 minutes before considering the 1-hour TTL.
   * **Fewer tools per state.** The 25 tool definitions are 13,667 characters, re-read with every request.
   * **Bound the history.** Summarise long calls, keeping the thinking-block rules for the model in use.
   * Batch processing does not apply to live calls; it fits offline work such as transcript labelling.
6. **Measure cost per successful order.** A cheaper call that confirms fewer orders, or more wrong ones, costs more per order. The decision metric is cost per correct confirmed order, with policy violations held at zero.

---

## 7. Calling productivity and manual effort

* **Agent capacity.** At 180 s per call, one agent channel completes at most 20 connected calls an hour. Capacity grows with channels; the proposed peak is 7,500 concurrent calls.
* **Human capacity.** A human telecaller completes P connected calls a day.

```
equivalent person-days   = N ÷ P
escalation person-days   = N × e × h ÷ 315
net person-days          = equivalent − escalation
manual-effort reduction  = net ÷ equivalent
```

| Per day, 500,000 connected calls | Conservative (P = 100, e = 8%) | Base (P = 80, e = 5%) | Optimistic (P = 60, e = 2%) |
|---|---|---|---|
| Person-days of calling the agent does | 5,000 | 6,250 | 8,333 |
| Person-days of escalations it creates | 762 | 476 | 190 |
| **Net person-days** | **4,238** | **5,774** | **8,143** |
| Manual-effort reduction | 85% | 92% | 98% |

* These are capacity equivalents, not headcount savings. They count as savings only for calls people make today. Calls nobody would otherwise make are new capacity, valued through §4, not here.
* The value of freed time depends on redeploying it to work the agent cannot do: new-outlet activation, merchandising, credit, and complaint resolution. That is a management decision; this document does not claim it.

---

## 8. Net contribution and break-even

The two missing inputs, margin and human cost, are Marico's own figures. The estimate therefore stops at break-even values.

```
net contribution per connected call
    = m × incremental GOV per call                        (§4)
    + human calling cost avoided per call                  (only for calls people make today)
    − (priced cost + 3T + I + e × h × H)                   (§5)
```

**Break-even margin.** If no human cost is avoided, the agent pays for itself when m ≥ priced cost per call ÷ incremental GOV per call (with T = I = H = 0):

| | Conservative | Base | Optimistic |
|---|---|---|---|
| Priced cost per call ÷ incremental GOV per call | ₹36.70 ÷ ₹34.06 | ₹18.31 ÷ ₹161.58 | ₹10.29 ÷ ₹477.61 |
| **Break-even contribution margin m** | **108%** | **11.3%** | **2.2%** |
| Same with Sonnet 5.5 (if it passes the evaluation) | 61% | 6.7% | 1.3% |

**Break-even against human calling.** If the calls replace calls people make today, the agent's priced cost per call is lower when a telecaller's fully loaded day costs more than priced cost × P. Telephony is left out because it applies to both.

| | Conservative | Base | Optimistic |
|---|---|---|---|
| **Break-even telecaller cost per day** | **₹3,670** | **₹1,464** | **₹618** |

**Reading the results.**

* **Conservative.** The incremental revenue does not pay for Opus at any margin: the priced cost per call (₹36.70) exceeds the incremental GOV per call (₹34.06). The case would rest on replacing existing calling effort, or on a cheaper model passing the evaluation (with Sonnet, the break-even margin is 61%, still not credible for FMCG distribution).
* **Base.** The agent breaks even at a contribution margin of about 11% on incremental GOV, before telephony and infrastructure.
* **Optimistic.** It breaks even at about 2%.
* The result is most sensitive to *i*, the share of orders that would not otherwise happen. That is why the pilot's holdout design matters more than any cost lever.

---

## 9. Operational efficiency

These effects follow from how the prototype is built and tested. Their size in rupees is not estimated.

| Effect | Mechanism | How to measure it in the pilot |
|---|---|---|
| No order re-keying | The order is created as structured lines and written to the outbox in the confirm transaction; the console shows the stored record | order-entry error rate against the current channel |
| Every order is read back and explicitly confirmed | The backend renders the read-back; a deterministic interpreter checks the confirmation | share of disputed orders |
| No over-selling of the stock snapshot | Atomic reservation, net of other orders | orders rejected by distributors for stock |
| Do-not-call is enforced before any speech | The start-of-call check; triggers in the database | do-not-call violations (target 0) |
| Exceptions arrive structured | Callbacks (with the agreed time), complaints, escalations and insights as records | time from complaint to human contact |
| Faster order-to-distributor time | The outbox event is created at confirmation | time from confirmation to OMS acknowledgement |

---

## 10. What would change these estimates

| Risk | Effect |
|---|---|
| Live model behaviour differs from the scripted calls (more or fewer requests, longer replies, more thinking) | LLM cost per call scales with requests, history length and output |
| Real tokens per character differ from 2.5–3.5, for example in Devanagari text | LLM cost scales inversely; measured in E1 |
| The cache-hit ratio is below the assumed 80–100% | about ₹0.52 per call for each percentage point in the base case; below about 23%, caching costs more than turning it off |
| Pauses of more than 5 minutes between turns (no silence timeout exists yet) | the call's cache entries expire, and the next request rewrites its whole input at the write price; this shows up as a lower k |
| The state note at the end of a turn's first request cannot hold the cache breakpoint | the note is billed at $4.00, then re-written at $5.00 by the next request; a small increase that the script does not include (§5.2) |
| Retailers dislike AI calls or confirm less (the strict "Haan, confirm" rule adds a turn) | lower c, higher cost per order |
| Few agent orders are truly incremental | incremental GOV falls in proportion to *i*; the break-even margin rises |
| Real answer rates in the 17:00–19:00 peak | coverage and channel sizing |
| Regional-language demand | addressable share stays near 30% until languages are added |
| Telephony and enterprise pricing | adds 3T per call; may change the ranking of components |
