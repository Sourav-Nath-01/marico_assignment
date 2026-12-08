# Business logic (Phase 2: retailer intelligence and recommendations)

This document describes the deterministic business layer built on the Phase 1
data foundation: what it computes, the exact formulas, the safeguards, and what
it deliberately does not do. It contains no LLM, voice, API, frontend, order,
reservation or campaign-execution code.

All figures below come from the synthetic dataset (snapshot 2026-11-20). The
counts are pinned by tests (`test_documented_status_counts`,
`test_documented_tag_outcomes`, the due-count and resolver tests), so a data or
logic change that alters them fails the test suite.

## 1. Modules

| Module | Responsibility | I/O |
|---|---|---|
| `app/domain/context.py` | `RetailerContext`: one retailer's current data, historical purchase summaries and the mapped distributor's stock snapshot, kept separate and cross-validated | pure |
| `app/domain/replenishment_due.py` | Retailer-level due-ness (LatestOrderAge formula) | pure |
| `app/domain/sku_resolver.py` + `sku_aliases.json` | Product request -> exactly one SKU, or an explicit ambiguity / not-found result | pure |
| `app/domain/quantity.py` | Spoken quantity -> whole sellable units, or a structured reason why not | pure |
| `app/domain/quantity_proposal.py` | Contract for the future language layer's quantity readings, and their validation | pure |
| `app/domain/inventory.py` | Stock check at the mapped distributor's snapshot | pure |
| `app/domain/pricing.py` | Illustrative line value at the distributor billing price | pure |
| `app/domain/recommendations.py` | Gates, SKU ranking, suggested quantities, exclusions | pure |
| `app/domain/alternatives.py` | Same-product pack alternatives for unavailable SKUs | pure |
| `app/domain/cross_sell.py` | Explicit tag-rule registry; validates tags against history and stock | pure |
| `app/domain/catalogue.py`, `units.py`, `errors.py`, `base.py` | Catalogue lookups, measure units, exceptions, frozen base model | pure |
| `app/services/retailer_intelligence.py` | Loads data through the Phase 1 repository and `Settings`, then calls the pure functions | SQLite (read only) |

Every result is an immutable Pydantic model with a status code. Expected
business outcomes (ambiguity, insufficient stock, do-not-call) are statuses;
exceptions are reserved for invalid arguments and broken data invariants
(`UnknownRetailerError`, `UnknownSkuError`, `InvalidQuantityError`,
`DistributorMismatchError`, `DataIntegrityError`, ...).

## 2. Kinds of information

| Kind | Source | What it may be used to say |
|---|---|---|
| Current reference data | `Retailer_Master`, `Retailer_Preferences` | identity, location, segment, mapped distributor, calling window, brands, purchase frequency, typical order value, do-not-call |
| Historical purchase summary | `Purchase_History` (one row per retailer-SKU) | "last ordered on ...", "averages N units a month" |
| Distributor stock snapshot | `Distributor_Inventory`, dated 2026-11-20 | "the snapshot of 2026-11-20 showed N units"; never "in stock now" |
| Unverified hint | `Cross_Sell_Tag` | nothing until validated against history (section 9) |

Purchase history never describes the retailer's current shelf stock, and the
inventory snapshot is never described as live stock. Every stock result and
every recommendation response carries the snapshot date, its age on the
business date and a disclosure sentence.

## 3. Identity and gating

* A retailer is identified only by its exact `Retailer_ID`. A name (or a
  lower-case / padded ID) raises `UnknownRetailerError`. Twenty names are
  shared by two or three retailers (e.g. "Anand Stores" = R039 Patna/D004 and
  R067 Mumbai/D007); `find_retailers_by_name` returns all candidates with
  `identified = False`.
* Recommendation gates, in order:
  1. do-not-call (R001, R025, R082) -> `BLOCKED_DO_NOT_CALL`: no due
     information, suggestions, alternatives or cross-sell are produced;
  2. not due -> `NOT_DUE`: due date and days until due only, no pitch;
  3. otherwise `READY` (1-3 suggestions) or `NO_ELIGIBLE_SKUS`.

## 4. Replenishment due-ness (retailer level)

```
LatestOrderAge(r, D) = MIN over r's supplied retailer-SKU records of (D - last_order_date)   [days]
due(r, D)            <=> LatestOrderAge(r, D) >= Purchase_Frequency_Days(r)
due_date(r)          = latest recorded last_order_date + Purchase_Frequency_Days(r)
```

`D` is `Settings.business_date` (default 2026-11-20, `MARICO_BUSINESS_DATE`).
LatestOrderAge is the age of the **latest recorded SKU purchase in the supplied
history**, not necessarily the retailer's latest overall purchase: the history
is a 10-SKU summary per retailer, not an order ledger.

| Business date | Due (before do-not-call and other restrictions) | `READY` | `NOT_DUE` | `BLOCKED_DO_NOT_CALL` |
|---|---|---|---|---|
| 2026-11-20 | 21 | 21 | 76 | 3 |
| 2026-12-07 | 85 | 83 | 14 | 3 |
| 2026-12-08 | 88 | 86 | 11 | 3 |

(85 and 88 include two due do-not-call retailers, which are blocked.) The pure
functions agree with the Phase 1 SQL accessor `latest_order_ages` for every
retailer on every tested date. Due-ness is a retailer-level decision and does
not use SKU ranking.

## 5. Recommendation algorithm (SKU level)

For a due, callable retailer `r` on business date `D`, for each purchase-history
record (SKU `s`), using stock at `r`'s mapped distributor only:

```
age(s)       = D - last_order_date(s)                                   [days]
pressure(s)  = age(s) / Purchase_Frequency_Days(r)                      exact fraction
cycle(s)     = ceil(Average_Monthly_Quantity_Units(s) x Purchase_Frequency_Days(r) / 30)
suggested(s) = min( max(cycle(s), MOQ(s)), snapshot_units(s) )
line(s)      = Distributor_Billing_Price_INR(s) x suggested(s)
```

1. **Exclude** (with a reason) any SKU whose average monthly quantity is 0
   (`ZERO_DEMAND`), whose snapshot stock is 0 (`OUT_OF_STOCK`), or whose
   snapshot stock is below its MOQ (`INSUFFICIENT_STOCK_FOR_MOQ`).
2. **Rank** the rest by pressure (highest first), then average monthly quantity
   (highest first), then SKU ID (ascending). This is a total order, so the
   result does not depend on input order; pressure is compared as an exact
   fraction, not a float.
3. **Return** the top three as primary suggestions; the rest are listed by ID
   (`further_eligible_sku_ids`).
4. Flags record every adjustment: `raised_to_moq`, `capped_by_stock`
   (suggested < cycle because the snapshot has fewer units). The cap is per
   retailer: a capped suggestion may use all snapshot units at that distributor;
   no allocation across retailers exists in this phase (see "Stock semantics").

Each suggestion returns the retailer, mapped distributor, SKU, display name,
last order date and quantity (historical), average monthly quantity, days since
last order, frequency, pressure, cycle quantity, MOQ, suggested quantity,
snapshot units and status, unit billing price, line value, snapshot date and an
explanation. The explanation shows the arithmetic and states that the quantity
estimates one normal replenishment cycle, not the retailer's shelf stock.

Because a retailer is due only when its *minimum* SKU age reaches the
frequency, every SKU of a due retailer has pressure >= 1.

**Stock semantics.** The per-retailer snapshot cap is kept. Every inventory
result, the stock check (`StockCheck`, section 8) and every suggestion
(`ReplenishmentSuggestion`), inherits one model, `SnapshotStockSemantics`, so
the same fields mean the same thing everywhere:

| Field | Value | Meaning |
|---|---|---|
| `stock_basis` | `synthetic_distributor_snapshot` | what the figure is |
| `snapshot_date` | 2026-11-20 | the date of the snapshot |
| `is_live_inventory` | always `False` | snapshot stock, not live |
| `is_reserved` | always `False` | nothing is held for this retailer |
| `fulfilment_guaranteed` | always `False` | no promise of delivery |
| `requires_order_time_revalidation` | always `True` | the future order-management engine must recheck stock |

`inventory_age_days` (days between the snapshot and the business date) is on
each `StockCheck` and, once per response, on `RecommendationResponse`. Stock
quantities are named `available_in_snapshot_units` in every Phase 2 result
(stock check, suggestion, exclusion, pack alternative, cross-sell target). Each
suggestion also has a computed `stock_note`, e.g. "11 units at D007 in the
synthetic snapshot of 2026-11-20: snapshot stock, not live; not reserved for
this retailer; other retailers' orders can consume it; to be revalidated by the
future order-management engine before any order; fulfilment not guaranteed."

The flags are `Literal` types, so a result claiming live, reserved or
guaranteed stock cannot be constructed (tests try each one). Every non-blocked
response also carries the shared-stock disclaimer. A capped explanation adds
"(not reserved; other retailers may order them)".

Example (2026-12-08): R061 and R063 are both mapped to D007, whose snapshot has
11 units of Livon Serum 50 ml (P013). R061 is suggested 9 and R063 11; each is
within the snapshot, together they exceed it (20 > 11). Both are told the stock
is shared and not reserved, the results do not depend on which retailer is
evaluated first, and nothing in the database changes. On that date 11
distributor-SKU pairs have combined suggestions above the snapshot. Stock
reservation and allocation are deliberately not introduced in Phase 2.

Integer arithmetic is used throughout (`ceil` as `-(-a*f // 30)`; rupees are
whole numbers), so repeated runs give byte-identical output.

## 6. SKU resolution

Input: any of SKU ID, product text, brand, pack size. Output status:
`RESOLVED` (exactly one SKU matches **all** supplied information),
`AMBIGUOUS` (every candidate returned, none chosen), `NOT_FOUND` (optional
`suggestions`, never confirmed), `INVALID_SKU_ID`. Every result has
`clarification_required` and `clarify` (`pack_size` when all candidates are
one product, otherwise `product`).

Matching:

1. Lower-case words; numbers split from units (`500ml` -> `500 ml`); curated
   token aliases from `sku_aliases.json` (e.g. `advanced` -> catalogue spelling
   `advansed`, `setwet` -> `set wet`, `deo` -> `deodorant`, Hindi `nariyal tel`
   -> `coconut oil`).
2. `<number> <unit>` is a pack size (ml / l / ltr / litre, g / kg). A number
   without a unit is never given one.
3. Filler words (`bottle`, `wala`) are ignored; relative sizes (`small`, `bada`)
   are ignored **and** never used to pick a pack.
4. If the remaining words equal a product name or curated alias, that product
   family matches; otherwise every SKU whose brand + name + category + aliases
   contain all the words matches. Exact names win, so "Saffola Oats" means
   P009/P010, not Saffola Masala Oats.
5. Brand and pack-size restrictions are applied identically on every path; an
   explicit SKU ID must exist and must agree with any other details supplied.
6. Unknown words get `difflib` spelling suggestions (cut-off 0.8), which are
   only ever `suggestions` on a `NOT_FOUND` result.

| Request | Result |
|---|---|
| Parachute 200 ml | AMBIGUOUS: P002, P004, P005 (clarify product) |
| coconut oil 500 ml | AMBIGUOUS: P001, P018 |
| Saffola Gold | AMBIGUOUS: P006, P007 (clarify pack size) |
| oats | AMBIGUOUS: P009, P010, P011 |
| Livon Serum | AMBIGUOUS: P012, P013 (clarify pack size) |
| Saffola | AMBIGUOUS: 8 SKUs across 6 products |
| Parachute Advanced Jasmine | RESOLVED: P004 |
| Parashute 500 ml | NOT_FOUND, suggestion P001 |
| Saffola Gold 10 litre | NOT_FOUND (no 10-litre pack), suggestions P006, P007 |

A test resolves every catalogue product by name alone (resolved only when the
product has one pack) and by name + pack (always exactly that SKU).

## 7. Quantity normalisation

`normalize_quantity(request, candidate_products)` never guesses, rounds, reads
history or creates a cart.

| Status | Meaning | Example |
|---|---|---|
| `RESOLVED` | one SKU, whole sellable units | "10 pieces"; "1 dozen" of a piece SKU = 12; "10 x 1 litre" of Saffola Gold = P006 x 10; "2 x 5-litre packs" = P007 x 2 |
| `AMBIGUOUS_PACKAGING` | one product, pack not stated; `options` listed | "10 litres" of Saffola Gold = 10 x P006 or 2 x P007 |
| `AMBIGUOUS_PRODUCT` | candidates from several products | "10" of P006 + P008 |
| `UNIT_UNKNOWN` | box / carton / case / peti / crate / dabba, or an unknown word | "2 boxes" |
| `UNIT_CONFLICT` | unit contradicts the product, or several units | litres of oats; dozen of a 1-litre pack or sachet; 5-litre packs of P006 |
| `INVALID_QUANTITY` | zero, negative, or fractional sellable units as stated | "1.5 pieces", "1.1 dozen", "0", "-3" |
| `QUANTITY_UNCLEAR` | no usable number, or a volume / weight that is a fractional number of packs | "a few more than last time"; "1.2 litre" or "750 ml" of a 500 ml SKU |

* A dozen is 12 pieces **only** for SKUs whose selling unit is `piece`.
* The physical quantity (e.g. 10,000 ml) is always reported separately from the
  number of sellable units.

**Physical-volume (or weight) conversion** happens only when all five hold:

1. the SKU is uniquely resolved (one candidate after any stated pack size);
2. the volume is explicit (a number with a measure unit);
3. the volume is exactly divisible by the pack size;
4. the result is a positive whole number of packs;
5. the units are compatible (volume for products sold by volume, weight for weight).

Example: "1 litre" of Parachute Coconut Oil 500 ml (P001) = 2 packs. The rule
never chooses between SKUs: a volume against several packs of one product is
`AMBIGUOUS_PACKAGING` even when only one pack divides it exactly ("3 litres" of
Saffola Gold lists only 3 x P006 as an option but still asks; "1 litre" of
Parachute Coconut Oil lists 5 x P002, 2 x P001 and 1 x P003 and does not pick
the 1-litre pack).

| Request | Candidates | Result |
|---|---|---|
| "1 litre" | P001 (500 ml) | `RESOLVED` P001 x 2, confirmation required |
| "2 kg" | P009 (500 g) | `RESOLVED` P009 x 4, confirmation required |
| "10 litres" | Saffola Gold P006, P007 | `AMBIGUOUS_PACKAGING`: 10 x P006 or 2 x P007 |
| "200 ml" | Livon Serum P012, P013 | `AMBIGUOUS_PACKAGING`: 2 x P012 or 4 x P013 |
| "1 litre" | P006 + P008 (two products) | `AMBIGUOUS_PRODUCT` |
| "2 boxes" | any | `UNIT_UNKNOWN` (no case-pack data) |
| "750 ml", "1.2 litre" | P001 (500 ml) | `QUANTITY_UNCLEAR` (1.5 / 2.4 packs; never rounded) |
| "1 litre" | P009 (sold by weight) | `UNIT_CONFLICT` |

Every `QuantityResult` carries: `original_text` (the words as given),
`requested` (amount, unit, pack size as read), `sku_id`, `physical_quantity`,
`sellable_units`, `conversion_explanation` (e.g. "1 litre (1000 ml) / 500 ml
per pack = 2 packs of Parachute Coconut Oil 500 ml (P001): exact") and
`retailer_confirmation_required`. The last is `True` when the sellable count was
derived by a conversion (volume or dozen): the agent reads the pack count back
before using it. It is separate from the explicit confirmation every order
needs, which belongs to a later phase. Unresolved results set
`clarification_required` instead.

### Multilingual quantity contract (for the future language layer)

No language layer, LLM or paid API exists in this phase.
`app/domain/quantity_proposal.py` fixes the interface the future layer must
provide and the validation its output goes through.

The language layer provides a `ProposedQuantity`:

| Field | Meaning |
|---|---|
| `original_expression` | the retailer's words, verbatim ("do darjan", "dhai litre", "ek peti") |
| `language` | detected language tag, informational |
| `amount` | proposed canonical number (Decimal), e.g. 2, 2.5 |
| `unit` | one of `unit`, `sachet`, `dozen`, `ml`, `litre`, `g`, `kg`, `box`, `carton`, `case`, `crate`; `None` for a bare number |
| `pack_size` | canonical measure label when a pack was named ("5 litre") |
| `confidence` | 0..1, the layer's confidence in this reading |
| `unresolved_reason` | set instead of a reading when none can be proposed |

The model has no stock, SKU, price or order fields and rejects unknown fields,
so the language layer cannot validate stock, pick a SKU or pack, round a
quantity, or confirm an order.

`validate_proposed_quantity(proposal, candidate_products)`:

1. unresolved or without an amount -> `QUANTITY_UNCLEAR`;
2. `confidence < MIN_QUANTITY_CONFIDENCE` (0.85) -> `QUANTITY_UNCLEAR`, with the
   reading kept in `requested` so the agent can ask "did you mean 2 dozen?";
3. otherwise `normalize_quantity` validates it exactly like typed input: whole
   positive quantities, unit compatibility, exact pack conversion, product and
   packaging ambiguity.

The original expression is preserved in every result.

**The confidence threshold is provisional.** 0.85 is an interpretation
threshold: below it the reading is not used and the retailer is asked. It is
not a calibrated probability that the reading is correct. The language layer's
scores have not been measured against real calls, and the value must be tuned
on labelled transcripts. A score at or above it only lets the reading reach
validation; it never relaxes a rule. **Regardless of confidence** (tests use
confidence 1.0):

| Situation | Outcome |
|---|---|
| ambiguous product, or a pack / volume that fits several packs | clarification (`AMBIGUOUS_PRODUCT`, `AMBIGUOUS_PACKAGING`) |
| box / carton / case / crate | clarification (`UNIT_UNKNOWN`; no case-pack data) |
| zero, negative or fractional sellable units; a fractional pack | rejected (`INVALID_QUANTITY`, `QUANTITY_UNCLEAR`) |
| stock | always validated independently by `check_stock` against the mapped distributor's snapshot (section 8); a quantity result carries no stock claim |
| order confirmation | never by the LLM: neither `ProposedQuantity` nor `QuantityResult` can carry one; orders and the retailer's explicit confirmation belong to a later phase |

## 8. Inventory and pricing safeguards

* `check_stock(context, sku_id, requested_units)` has no distributor parameter.
  The context can only hold the mapped distributor's stock (its validator
  rejects any other). The service accepts an optional
  `claimed_distributor_id` solely to refuse a mismatch.
* Outcomes: `AVAILABLE_IN_SNAPSHOT` (request <= snapshot, including equal),
  `PARTIAL` (0 < snapshot < request), `OUT_OF_STOCK`. A partial result reports
  the snapshot quantity (`available_in_snapshot_units`) and the shortfall but
  never rewrites the request; the retailer decides.
* `can_fulfil_against_snapshot` is `True` only for `AVAILABLE_IN_SNAPSHOT`. It
  means the snapshot figure covers the request, nothing more: the result also
  carries `is_live_inventory = False`, `is_reserved = False`,
  `fulfilment_guaranteed = False`, `requires_order_time_revalidation = True`,
  `snapshot_date` and `inventory_age_days`, and its message says "This is not
  a reservation and does not guarantee fulfilment" (section 5, "Stock
  semantics").
* Nothing is reserved or deducted (a test compares the whole database before
  and after).
* `snapshot_stock_status` is the dataset's own band for the snapshot figure
  (`Available` >= 16, `Low stock` 1-15, `Out of stock` 0; Phase 1 model
  `StockStatus`). It is a label from the source data, not a fulfilment claim.
* Pricing: `line value = Distributor_Billing_Price_INR x units`, whole rupees.
  MRP is never read; no discounts, taxes, schemes, margins or delivery charges
  exist or are invented. Quantities must be positive ints (`bool`, floats and
  strings are rejected).

## 9. Out-of-stock alternatives and cross-sell

**Alternatives.** For each usual SKU excluded for stock, other packs of the
**same product** with at least their MOQ in the mapped distributor's snapshot
are listed (`ALTERNATIVES_AVAILABLE_IN_SNAPSHOT`, otherwise `NO_ALTERNATIVE`)
with `requires_retailer_approval = True`, smallest pack first, with no
converted quantity. No cross-product substitution is proposed (the catalogue has no
substitution data; e.g. Set Wet gel and deodorant are not substitutes).

**Cross-sell.** Tags are hints. Each dataset tag maps to one rule:

| Tag | Rule | Evidence required in history | Target (must be absent from history and in stock) |
|---|---|---|---|
| Parachute 200 ml to 500 ml trade-up | `XS-PARACHUTE-TRADE-UP` (trade-up) | P002 Parachute Coconut Oil 200 ml | P001 (same SKU absent) |
| Saffola Oats cross-sell | `XS-SAFFOLA-OATS` | any other Saffola SKU (P006-P008, P011, P019, P020) | product Saffola Oats, P009/P010 (product absent) |
| Livon / Set Wet personal care cross-sell | `XS-LIVON-SET-WET` (brand complement) | Livon (P012/P013) **or** Set Wet (P014/P015), not both | brand: the other one |
| Saffola Gold replenishment | replenishment hint, never a cross-sell | P006/P007 | none: ranked like any usual SKU, not boosted |
| No clear opportunity | none | - | none |

**Livon / Set Wet rule.** Evidence-based and symmetric, with no target priority:

| History | Result |
|---|---|
| Livon, no Set Wet | `OPPORTUNITY`, target brand Set Wet |
| Set Wet, no Livon | `OPPORTUNITY`, target brand Livon |
| both | `ALREADY_PURCHASED`: no new cross-sell |
| neither | `CONTRADICTED_BY_HISTORY`: other personal-care purchases (e.g. P016 Parachute Hair Cream) are not evidence |

Set Wet has two products (Hair Gel, Deodorant) and Livon Serum two packs (100
ml, 50 ml). History gives no SKU evidence for either, so the offer is
brand-level and lists every in-stock SKU of the missing brand with
`clarification_required = True` and `clarify = "product"` (Set Wet) or
`"pack_size"` (Livon). Nothing is picked for the retailer. When only one SKU
is in stock (R003: P012 is 0 at D001), that SKU is offered without
clarification.

**Every assessment exposes:** `evidence` (the history records used: SKU,
brand, last order date, average monthly quantity), `target_level` (`sku`,
`product` or `brand`) and `target_name`, `eligibility` (why it qualifies:
evidence present, target absent, target in stock), `target_availability`
(snapshot units, MOQ and `offerable` for every target SKU), and the offer's
`clarification_required` / `clarify`. Every offer lists all offerable target
SKUs in SKU-ID order (presentation only) and has
`requires_retailer_approval = True`. Replenishment stays separate: a product or
brand already in the history is never offered as a cross-sell, and the Saffola
Gold tag is `NOT_A_CROSS_SELL`. Reasons cite only SKUs present in the history.

Outcomes on the dataset:

| Tag | Outcome | Retailers |
|---|---|---|
| Parachute 200 ml to 500 ml trade-up | OPPORTUNITY / ALREADY_PURCHASED / CONTRADICTED_BY_HISTORY | 6 / 6 / 11 |
| Saffola Oats cross-sell | OPPORTUNITY / ALREADY_PURCHASED | 3 / 10 |
| Livon / Set Wet personal care cross-sell | OPPORTUNITY / ALREADY_PURCHASED / CONTRADICTED_BY_HISTORY | 8 / 9 / 2 |
| Saffola Gold replenishment | NOT_A_CROSS_SELL / CONTRADICTED_BY_HISTORY | 18 / 4 |
| No clear opportunity | NO_OPPORTUNITY_TAG | 23 |

Livon / Set Wet detail: Set Wet only -> Livon: R003, R051, R091, R096; Livon
only -> Set Wet: R065, R084, R097, R098; both: R004, R013, R016, R017, R024,
R027, R068, R082, R092; neither: R029, R060.

Other statuses: `TARGET_UNAVAILABLE` (targets not in stock) and
`UNSUPPORTED_TAG` (no rule). 17 of 100 retailers receive an offer (28 under
the earlier, broader personal-care rule).

## 10. Assumptions and limitations

* **Snapshot staleness.** On 2026-12-08 the stock is 18 days old. It is used as
  the only stock figure, with disclosure; real deployment needs fresh stock.
* **Capping is per retailer; stock is shared.** A capped suggestion may use
  every snapshot unit, and several retailers may be offered the same units
  (section 5). No reservation or allocation exists in Phase 2; the future
  order-management engine must revalidate stock, and fulfilment is never
  promised.
* **History is a summary.** 10 SKUs per retailer, one record each. Absence of a
  SKU means "no recorded purchase", which is why cross-sell targets are phrased
  as "no record of".
* **Brand-level personal-care offers.** History cannot say which Set Wet
  product or which Livon pack suits a retailer, so the agent must ask; no
  priority is invented.
* **Quantity text parsing** covers digits and the listed unit words only (no
  number words such as "ten" / "das"). Spoken and multilingual quantities must
  come through the `ProposedQuantity` contract (section 7); the layer that
  produces them is not built yet.
* **Quantity confidence threshold** (0.85) is a provisional interpretation
  threshold, not a calibrated probability of correctness; it must be tuned on
  labelled transcripts. It never overrides the validation rules above.
* **Resolver vocabulary** is curated for a 20-SKU catalogue; new SKUs need new
  aliases. No embeddings or ML are used.
* **Calling windows and callbacks** are not evaluated here (design in
  `architecture_decisions.md` AD-02); due-ness counts are before those
  restrictions.
