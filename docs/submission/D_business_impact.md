# Deliverable D: Business impact assessment

> **Every number in this document is an estimate. None is a measured business result, and none is a Marico figure.**
>
> * No live call has been made. Answer, conversion, acceptance, uplift and escalation rates are **assumptions** for a pilot to measure.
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
| Model output characters (text and tool calls, as JSON) | 2,526 | 513–4,384 |
| Characters the agent speaks | 803 | 209–1,724 |
| Example cross-sell line | T11: Saffola Oats 1 kg × 5 at ₹280 = **₹1,400** | — |

These are properties of the prototype's code and scripts: how many requests it makes and how much text it sends. They are **not** proof of what a live model would use. A live model may take more or fewer tool rounds, and real token counts depend on the tokenizer (§5.2).

### 1.3 Published prices and identifiers

| Item | Identifier | Price | Source |
|---|---|---|---|
| Claude Opus 5.5, **the configured default** | `claude-opus-5-5` (`backend/app/agent/settings.py`) | $4.00 input, $5.00 5-minute cache write, $0.20 cache read, $20.00 output, per million tokens | Anthropic pricing page, platform.claude.com/docs/en/about-claude/pricing, read 2026-12-09 |
| Claude Sonnet 5.5 | `claude-sonnet-5-5` | $2.00 / $2.50 / $0.10 / $10.00 | same |
| Claude Haiku 5.5 | `claude-haiku-5-5` | $0.10 / $0.125 / $0.01 / $0.50 for prompts up to 100,000 tokens (the prototype's largest request is about 18,000) | same |
| Sarvam speech-to-text | configured `saaras:v4` | ₹0.49 per minute, pay-as-you-go first tier (volume tiers ₹0.45 / ₹0.41 / ₹0.38). The pricing page does not name the model. | sarvam.ai/api-pricing, read 2026-12-09 |
| Sarvam text-to-speech | configured `bulbul:v3`; alternative `bulbul:v4-flash` | ₹3.00 (v3) / ₹2.00 (v4 Flash) per 1,000 characters, first tier | same |
| Exchange rate | — | **₹92.54 per US$** | ECB reference rate for 2026-12-08, via api.frankfurter.dev, read 2026-12-09 |

**Model ID check.** The configured ID `claude-opus-5-5` is a current model on Anthropic's model list, and the price above is the one listed for that ID. Thinking is always on for this model; the prototype sets `effort: low` and lets thinking tokens bill as output.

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
| Thinking tokens per model request (effort `low`) | 300 | 150 | 50 | assumption; unmeasured |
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
| LLM inference | (cache-write tokens × write price + cache-read tokens × read price + output tokens × output price) × FX | published price; measured requests and characters; assumed characters per token and thinking tokens |
| Speech-to-text | billed minutes × ₹0.49 | published price; assumed minutes |
| Text-to-speech | spoken characters ÷ 1,000 × ₹3.00 (v3) or ₹2.00 (v4 Flash) | published price; measured characters |
| Telephony | 3 × T per connected call (connected minutes only; add ringing if the contract bills it) | **parameter T** |
| Infrastructure | I | **parameter I** |
| Human escalation | e × h × H | **parameter H** |

### 5.2 Tokens and LLM cost per call

**Method.**

* Take each of the 30 scripted calls' measured input size for every request.
* Apply prompt caching as the prototype configures it (top-level `cache_control`):
  * the first request writes its whole input to the cache;
  * each later request reads the previous request's input and writes only the new part.
* Convert characters to tokens at the scenario's rate.
* Add the thinking tokens, billed as output.
* Average over the 30 calls.

| Mean per connected call | Conservative | Base | Optimistic |
|---|---|---|---|
| Input tokens per request | 10,781 | 8,984 | 7,701 |
| Output tokens per request, thinking included | 380 | 217 | 107 |
| Input tokens per call: cache writes + cache reads | 13,283 + 127,293 | 11,069 + 106,077 | 9,488 + 90,923 |
| Output tokens per call | 4,801 | 2,737 | 1,353 |
| **Opus 5.5, cached (as configured)** | **$0.188 (₹17.39)** | **$0.131 (₹12.15)** | **$0.093 (₹8.58)** |
| Opus 5.5, no caching | $0.658 | $0.523 | $0.429 |
| Sonnet 5.5, cached | $0.094 (₹8.69) | $0.066 (₹6.08) | $0.046 (₹4.29) |
| Haiku 5.5, cached | $0.005 (₹0.49) | $0.004 (₹0.35) | $0.003 (₹0.26) |

Sonnet and Haiku are shown for **price only**. Neither has been evaluated on this task, so neither is assumed to give the same quality (§6).

**What would replace the assumptions.** In stage E1, the recorded request snapshots go through Anthropic's token-counting endpoint, which measures input tokens without running the model. Live test calls then record `usage` from each response: input, cache read, cache write and output, thinking included. Those replace both the characters-per-token and the thinking-token assumptions.

### 5.3 Cost per connected call and per confirmed order

Components with a price source: the LLM (Opus 5.5, cached), speech-to-text and text-to-speech.

| | Conservative | Base | Optimistic |
|---|---|---|---|
| LLM | ₹17.39 | ₹12.15 | ₹8.58 |
| Speech-to-text | ₹1.47 | ₹0.98 | ₹0.49 |
| Text-to-speech | ₹3.60 | ₹2.40 | ₹1.60 |
| **Priced cost per connected call** | **₹22.46** | **₹15.53** | **₹10.67** |
| **Per confirmed order** (÷ c) | **₹224.6** (c = 10%) | **₹77.7** (c = 20%) | **₹35.6** (c = 30%) |
| As a share of AOV_agent | 3.5% | 1.2% | 0.5% |
| Same, with Sonnet 5.5: per call / per order | ₹13.76 / ₹137.6 | ₹9.46 / ₹47.3 | ₹6.38 / ₹21.3 |

Add the parameterised components to each connected call:

* **Telephony:** + 3 × T. That is ₹0.30 for every ₹0.10 per minute.
* **Human escalation:** + e × 6 × H. For every ₹1 per minute of human cost, that is ₹0.48 / ₹0.30 / ₹0.12.
* **Infrastructure:** + I.

Divide by c for the cost per order.

### 5.4 What the Opus cost means at 5 lakh calls a day

| LLM bill per day, 500,000 connected calls | Conservative | Base | Optimistic |
|---|---|---|---|
| Opus 5.5 (configured) | $93,900 (₹86.9 lakh) | $65,700 (₹60.8 lakh) | $46,300 (₹42.9 lakh) |
| Sonnet 5.5 | $47,000 | $32,800 | $23,200 |
| Haiku 5.5 | $2,700 | $1,900 | $1,400 |

* In the base case, the Opus bill is about **$24 million a year** (365 days), or about ₹222 crore.
* The model is about 78% of the base priced cost per call. The reason is the design, not the model price alone: 12.63 requests per call, each re-sending the growing history and a 20,000-character prefix.
* Opus was chosen for the prototype because order capture has to be right before it is cheap. At this scale, it is a starting point for evaluation, not a production choice. A difference of ₹1 per call is ₹5 lakh a day.

---

## 6. Cost-optimisation strategy

Each lever is a hypothesis until the evaluation shows quality holds. The order of work:

1. **Build the evaluation first.** Use the 31 scripted scenarios plus consented, corrected pilot transcripts. Measure order accuracy (lines, quantities, totals against the confirmed record), policy violations (do-not-call, unsupported claims, confirmation without consent), task completion, turns, latency and cost. No cheaper option goes live without passing it.
2. **Benchmark cheaper models** on that evaluation: Sonnet 5.5 and Haiku 5.5 against Opus 5.5, each at more than one effort level. The price tables above show what each would save *if* it passes. They say nothing about whether it will.
3. **Route by difficulty.** Use a small model for simple, high-volume turns: identity, permission, "call me later", a plain reorder of the recommended quantity. Route complex or sensitive turns to a stronger model: complaints, disputes, negotiation, code-mixed or low-confidence speech, and anything near confirmation. The state machine already knows the call state, so a router has the signal it needs. Switching models in the middle of a call has its own constraints, because earlier thinking blocks belong to the model that wrote them. The simplest design therefore picks one model per call from the retailer's context and the call type, and adds mid-call routing only if the evaluation shows it pays.
4. **Keep facts deterministic.** Prices, stock, quantities, totals, eligibility, validation and confirmation already come from code. Pre-computing the retailer's context and recommendations before dialling removes tool rounds whose only job is to fetch them. Fewer requests per call cut cost and latency in proportion.
5. **Caching and context.**
   * **Share the static prefix across calls.** Today the system prompt names the retailer in its first lines, so only the tool definitions are identical across calls. With a cache breakpoint after the tools, the base Opus cost falls from $0.131 to $0.109 per call. Moving the retailer lines after the static instructions as well gives $0.099. Both are estimates from the same script.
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
| Priced cost per call ÷ incremental GOV per call | ₹22.46 ÷ ₹34.06 | ₹15.53 ÷ ₹161.58 | ₹10.67 ÷ ₹477.61 |
| **Break-even contribution margin m** | **66%** | **9.6%** | **2.2%** |

**Break-even against human calling.** If the calls replace calls people make today, the agent's priced cost per call is lower when a telecaller's fully loaded day costs more than priced cost × P. Telephony is left out because it applies to both.

| | Conservative | Base | Optimistic |
|---|---|---|---|
| **Break-even telecaller cost per day** | **₹2,246** | **₹1,242** | **₹640** |

**Reading the results.**

* **Conservative.** The incremental revenue alone does not pay for Opus: a 66% margin is not credible for FMCG distribution. The case would rest on replacing existing calling effort, or on a cheaper model passing the evaluation (with Sonnet, the break-even margin falls to 40%).
* **Base.** The agent breaks even at a contribution margin of about 10% on incremental GOV, before telephony and infrastructure.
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
| Retailers dislike AI calls or confirm less (the strict "Haan, confirm" rule adds a turn) | lower c, higher cost per order |
| Few agent orders are truly incremental | incremental GOV falls in proportion to *i*; the break-even margin rises |
| Real answer rates in the 17:00–19:00 peak | coverage and channel sizing |
| Regional-language demand | addressable share stays near 30% until languages are added |
| Telephony and enterprise pricing | adds 3T per call; may change the ranking of components |
