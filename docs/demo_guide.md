# Demo guide (Phase 5 console)

How to run the 13 featured demonstration calls in the browser console, and what each one
shows. Everything here works in **SIMULATED** mode with no credentials and no paid requests:
the model replies are scripted, speech-to-text returns the script's next line, and
text-to-speech is a chime, not a voice. For how the pieces fit together, see
`voice_architecture.md`. For the reviewer's short path, see
`submission/A_prototype_and_demo.md`.

## 1. Start

You need two terminals. Run all commands from the repository root, after the Setup in
`README.md` (virtual environment and `pip install`).

```bash
# once, before the first start - create and load the database (idempotent; safe to re-run)
cd backend && ../.venv/bin/python -m app.data.loader && cd ..

# terminal 1 - the API (http://127.0.0.1:8000)
cd backend && ../.venv/bin/python -m app.api.server

# terminal 2 - the console (http://127.0.0.1:5173)
cd frontend && npm install && npm run dev
```

Open **http://127.0.0.1:5173** in Chrome, Edge or Firefox. The microphone works on
`localhost` / `127.0.0.1` without HTTPS. Allow microphone access when the browser asks.

Prerequisites: Python 3.12 and Node.js 20 or later (with `npm`). If the database has not
been created, the API refuses to start, exits with status 2 and prints the loader command
to run. A database with the wrong schema is refused the same way.

The ports are fixed: Vite stops instead of moving to another port if 5173 is taken. Change
them with `MARICO_API_PORT` / `--port` and, for the console, `MARICO_API_URL`.

Single-process alternative: `cd frontend && npm run build`, then start only the API and
open **http://127.0.0.1:8000/**. The API serves the built console itself.

## 2. The console

| Area | What it shows |
|---|---|
| **A** Retailers (left) | The 13 featured demo calls, search across the 100 retailers, and the selected retailer's ID, name, city, preferred language, distributor, outlet, do-not-call status, and calling window with an *open now* / *closed now* badge (IST). The badge is information only: demo calls are not gated by the window, and the console says so when it is closed. Do-not-call is always enforced |
| **B** Call (centre) | Mode (SIMULATED / LIVE), Start and End, **Speak / Stop & send**, speech language, the speaking indicator with **Stop**, provider badges, errors and notices, the next scripted line with **Send as text**, and the free-text box (LIVE) |
| **C** Transcript | Agent and retailer turns. Voice turns show the original transcript, its language and confidence, and the provider (SIMULATED or LIVE) |
| **D** Intelligence (right) | Tabs: *Context* (history, due status), *Recs* (recommendations), *SKU & stock* (resolution, quantity checks, stock, alternatives), *Tools* (every tool call with its result code) |
| **E** Order | Draft or confirmed order: product, pack, quantity, billing price, line totals, total, confirmation status, distributor (mock OMS) integration status. For a confirmed order, the outbox event's delivery state (*pending, not delivered*) and the **structured order record**: the stored `ORDER_CONFIRMED` JSON payload with its SHA-256. The console never delivers it |
| **F** Exceptions | Callbacks, complaints, escalations, do-not-call requests and blocks, market insights |

The badges in the top bar and on each provider always say **SIMULATED** or **LIVE**.

## 3. Running a demo

1. Click a demo in **Demo calls**. This selects the retailer and the script.
2. Click **Start simulated call**. The agent's opening line appears and a short chime plays.
   The chime is the simulated stand-in for speech: SIMULATED mode does not synthesise a
   voice.
3. For each turn, either:
   * click **Send as text** to send the scripted retailer line, or
   * click **Speak**, say anything, then click **Stop & send**. The recording is uploaded
     and validated as real audio. In SIMULATED mode the scripted transcriber then returns
     the script's next line, and the transcript is labelled SIMULATED.
4. Watch the transcript, the intelligence tabs and the order panel update after every turn.
   Text and voice can be mixed freely; the cart and state carry across.
5. The call ends on the retailer's goodbye, or click **End call**.

To interrupt the agent, click **Stop** next to the speaking indicator, or simply click
**Speak** (barge-in). If a recording is rejected, for example as too short, too long, the
wrong format or silent, the error says why and the call stays as it was: continue by text
or try again.

## 4. The featured demos

| # | Demo | Scenario | Retailer | Watch for | Expected result |
|---|---|---|---|---|---|
| 1 | Normal Hindi ordering | D01 | R039 Anand Stores | AI disclosure, identity, then permission before any history. The agent then quotes R039's two most overdue SKUs from the tool result: Saffola Oats 1 kg (7 October, 14 पीस) and Saffola Peanut Butter 340 g (8 October, 17 पीस); the demo's check fails if any figure differs from the data. The retailer orders Parachute 500 ml × 20 (last order 16 on 26 October). Hindi read-back "20 पीस, ₹176 प्रति पीस = ₹3520" | Order confirmed: P001 × 20, ₹3,520; integration *pending*; structured record shown, not delivered |
| 2 | English conversation | D02 | R039 | The retailer asks for English. The same history line in English ("Saffola Oats 1 kg (last ordered on 7 October, 14 pieces) …"), checked against the data; read-back "12 pieces at INR 176 each = INR 2112" | Order confirmed: P001 × 12, ₹2,112 |
| 3 | Hindi → English switch | CS05 | R039 | Turn 4 switches to English; the cart is kept; language history in the state | Order confirmed in English |
| 4 | Ambiguous Parachute SKU | CS12 | R039 | "Parachute small bottle" → *SKU & stock* shows `AMBIGUOUS` with candidates; one question; nothing added | Order confirmed: P002 (200 ml) × 10, ₹840 |
| 5 | Saffola Gold 10-litre | T08 | R039 | "10 litre" is not a pack: pack and packaging are asked, not assumed | Order confirmed with the pack the retailer chose |
| 6 | Out of stock | CS03 | R039 | The engine refuses the unavailable SKU; one in-stock alternative is offered | Order confirmed with the alternative |
| 7 | Quantity correction | CS04 | R039 | 10 → 15 after the read-back: the old read-back is voided and a fresh one is given | Order confirmed: P001 × 15 |
| 8 | Complaint | CS06 | R039 | Complaint recorded with a HIGH escalation; selling stops (*Exceptions*) | Call ended, outcome *Escalated* |
| 9 | Callback | CS02 | R039 | Busy retailer: a callback is queued for a person; no time is promised | Call ended, outcome *Callback requested* |
| 10 | Do-not-call | T05 | R001 | Blocked at start: no opening line, no speech, no model request | *Blocked before any speech or model request: workbook Do_Not_Call flag* |
| 11 | Recommendation from purchase history | T06 | R039 | *Recs*: P010 Saffola Oats 1 kg first at 7 units (hover: 44 days since last order on an 11-day cycle; ceil(17 × 11 / 30) = 7). *Tools*: `ACCEPTANCE_NOTED` before `add_order_item` | Order confirmed: P010 × 7, ₹1,960 |
| 12 | Cross-sell accepted | T11 | R063 Mahalaxmi Mart | After Parachute 500 ml × 12, *Tools* shows `evaluate_cross_sell` → `OPPORTUNITY` (other Saffola SKUs in history, no Saffola Oats, Oats in stock). Both packs are offered; the retailer picks 1 kg × 5 | Order confirmed: P001 × 12 + P010 × 5, ₹3,512 |
| 13 | Declines today, agrees to a callback | D03 | R039 | The recommendation is declined (`DECLINE_RECORDED`) and nothing is ordered. The callback is recorded only when the retailer agrees ("kal dopahar 1 baje"). *Exceptions* shows their words, earliest 13:00 and `PENDING_HUMAN_SCHEDULING`. 13:00 is inside R039's 12:00-14:00 window (panel A), and the agent says so; a time outside the window would carry a note. No exact time is promised | Call ended, outcome *Callback requested*; no order |

All 13 demos were run through the current console in Chrome with a fake microphone on
2026-12-09 (`frontend/scripts/e2e.mjs`, results in `docs/screenshots/e2e_result.json`).
Each demo reached the expected result in the table, with no console errors. In that run:
* ten voice turns were recorded and uploaded as WAV;
* the scripted transcriber returned each demo's next line, labelled *simulated STT · demo
  script line (not recognised)*;
* every reply played as the chime, labelled *simulated chime — not speech*.

**Screenshots** (`docs/screenshots/`, all SIMULATED mode; no LIVE provider was used for any of them):

| File | Shows |
|---|---|
| `00_dashboard.png` | Main dashboard: demo list, retailer R039, call controls, empty panels, *SIMULATED providers* and *Live mode off* |
| `01_hindi_readback.png` | Demo 1: Hindi read-back waiting for explicit confirmation |
| `02_hindi_confirmed.png` | Demo 1: normal confirmed order (P001 × 20, ₹3,520), stock reserved |
| `03_hindi_context.png` | Demo 1: *Context* tab with R039's purchase history |
| `16_order_record_json.png` | Demo 1: the structured order record (JSON, SHA-256) with outbox status *PENDING*, not delivered |
| `04_english_readback.png` | Demo 2: English read-back |
| `05_ambiguous_sku.png` | Demo 4: ambiguous "Parachute small bottle": one question, nothing added |
| `06_saffola_gold_ambiguity.png` | Demo 5: Saffola Gold 10 litres: pack and packaging asked |
| `07_out_of_stock.png` | Demo 6: out-of-stock SKU refused, in-stock alternative offered |
| `08_quantity_correction.png` | Demo 7: quantity corrected after the read-back; fresh read-back |
| `09_complaint.png` | Demo 8: complaint recorded with HIGH escalation |
| `10_callback.png` | Demo 9: busy retailer, callback queued for a person |
| `11_language_switch.png` | Demo 3: Hindi → English switch with the cart kept |
| `12_dnc_blocked.png` | Demo 10: R001 blocked before any speech or model request |
| `13_recommendation.png` | Demo 11: *Recs* tab (Saffola Oats 1 kg × 7 first) and the agent offering it |
| `14_cross_sell.png` | Demo 12: Saffola Oats cross-sell accepted; two-line read-back (₹3,512) |
| `15_callback_declines_today.png` | Demo 13: no order today; callback recorded in the retailer's words, earliest 13:00, pending human scheduling |

Screenshots from the LIVE-path run against fake providers (`e2e_live_fake.mjs`) are
deliberately **not** kept here (section 5).

To repeat the browser run, Chrome or Chromium is required:
`CHROME_PATH=/path/to/chrome npm run e2e` from `frontend/`, with the API running. If
`CHROME_PATH` is not set, the script tries `/usr/bin/google-chrome`. Point it at the API's
own console with `CONSOLE_URL=http://127.0.0.1:8000` after `npm run build`. Set
`E2E_SCREENSHOT_DIR` to write elsewhere instead of replacing these screenshots.
`backend/tests/test_api_demos.py` plays every demo (1-13) by text, fully by voice and
mixed. It checks that the replies, final state, outcome and order match the Phase 4
scenario runner's, apart from the generated order IDs.

The other 18 scripted scenarios (the 13 workbook Call_Scenarios not featured above, and five
Phase 4 test cases) are under **More scripted scenarios** in panel A.

## 5. LIVE mode (paid, optional)

LIVE mode uses the Anthropic API for the model and Sarvam for speech. It was run with real
credentials on 2026-12-10: six calls with a real microphone, three confirmed orders
(`voice_architecture.md` §9c). Its code path can also be run in a browser against local
fakes (below), which checks the wiring without paid requests.

```bash
ant auth login                       # or: export ANTHROPIC_API_KEY=...  (Claude Console)
export SARVAM_API_KEY=...            # from the Sarvam dashboard; never commit it
export MARICO_LIVE_MODE=1
cd backend && ../.venv/bin/python -m app.settings     # check the configuration first
../.venv/bin/python -m app.api.server
```

`python -m app.settings` lists every setting and any invalid value, and says whether each
credential is present. The server refuses to start with an invalid value. Every tunable is
listed, empty, in `.env.example`, with its default. Neither command prints a key.

If LIVE is enabled but no Anthropic credential can be found, the console shows *Live LLM
not configured*. Starting a LIVE call then returns `LLM_NOT_CONFIGURED` and nothing is sent
anywhere. SIMULATED calls still work. In the console:

1. Switch the mode to **LIVE** and select any contactable retailer. Scripts are not used.
2. Start the call and speak or type freely.
3. Choose the speech language (Hindi, English, Hinglish or Auto) before each utterance.

Without `SARVAM_API_KEY`, LIVE calls are text-only. Do-not-call requests and confirmed
orders persist across LIVE calls in a temporary copy of the database. To write to
`backend/var/marico.db`, set `MARICO_API_PERSIST=1`.

To confirm that LIVE voice really works, follow the checklist in
[voice_architecture.md, section 9b](voice_architecture.md#9b-verifying-live-voice-with-real-credentials).
It can be called working only after your own speech is recognised and a spoken reply is
heard.

**LIVE code path against fakes (no credentials, nothing paid).** This starts three
processes, all from the repository root. The fake keys are in
`backend/tests/voice_helpers.py`.

```bash
cd backend && ../.venv/bin/python tests/fake_provider_server.py --port 8765 --scenario D01
cd backend && MARICO_LIVE_MODE=1 MARICO_API_PORT=8001 \
  SARVAM_BASE_URL=http://127.0.0.1:8765 ANTHROPIC_BASE_URL=http://127.0.0.1:8765 \
  SARVAM_API_KEY=<fake Sarvam key> ANTHROPIC_API_KEY=<fake Anthropic key> \
  ../.venv/bin/python -m app.api.server
cd frontend && npm run build && node scripts/e2e_live_fake.mjs
```

The console will show LIVE badges, because the API really is in LIVE mode and the
adapters are real. The "recognised" text is only the demo script's next line, and the
"speech" is a tone. Do not use screenshots from this run as evidence of live voice.

## 6. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| "Speak" is disabled | No call in progress, a turn is running, or LIVE without a Sarvam key (use text) |
| `MICROPHONE` error | The message names the cause: permission denied, no microphone, microphone in use, or the page is not on localhost/HTTPS |
| `LLM_NOT_CONFIGURED` | LIVE without an Anthropic credential (or an unreadable `ant` profile); set `ANTHROPIC_API_KEY` or run `ant auth login`, then restart the API, or use SIMULATED |
| Server exits with "configuration problems" | A `MARICO_*`/`SARVAM_*` value is invalid; the message names each variable; `python -m app.settings` lists them all |
| `SCRIPT_MISMATCH` | SIMULATED text must be the scripted line; use **Send as text**, or LIVE mode |
| `TOO_MANY_CALLS` | End a call (8 can be active) |
| Console shows "Failed to fetch" | The API is not running on 127.0.0.1:8000 |
| Port already in use | Another process holds 8000 or 5173; stop it or change the port |
