# Demo guide (Phase 5 console)

How to run the ten demonstration calls in the browser console, and what each one shows.
Everything here works in **SIMULATED** mode with no credentials and no paid requests.
For how the pieces fit together, see `voice_architecture.md`.

## 1. Start

You need two terminals. Run all commands from the repository root.

```bash
# terminal 1 - the API (http://127.0.0.1:8000)
cd backend && ../.venv/bin/python -m app.api.server

# terminal 2 - the console (http://127.0.0.1:5173)
cd frontend && npm install && npm run dev
```

Open **http://127.0.0.1:5173** in Chrome, Edge or Firefox. The microphone works on
`localhost` / `127.0.0.1` without HTTPS. Allow microphone access when the browser asks.

The ports are fixed: Vite stops instead of moving to another port if 5173 is taken. Change
them with `MARICO_API_PORT` / `--port` and, for the console, `MARICO_API_URL`.

Single-process alternative: `cd frontend && npm run build`, then start only the API and
open **http://127.0.0.1:8000/**. The API serves the built console itself.

If the database does not exist yet, run `../.venv/bin/python -m app.data.loader` in
`backend/` first.

## 2. The console

| Area | What it shows |
|---|---|
| **A** Retailers (left) | The ten demo calls, search across the 100 retailers, and the selected retailer's ID, name, city, preferred language, distributor, outlet, calling window and do-not-call status |
| **B** Call (centre) | Mode (SIMULATED / LIVE), Start and End, **Speak / Stop & send**, speech language, the speaking indicator with **Stop**, provider badges, errors and notices, the next scripted line with **Send as text**, and the free-text box (LIVE) |
| **C** Transcript | Agent and retailer turns. Voice turns show the original transcript, its language and confidence, and the provider (SIMULATED or LIVE) |
| **D** Intelligence (right) | Tabs: *Context* (history, due status), *Recs* (recommendations), *SKU & stock* (resolution, quantity checks, stock, alternatives), *Tools* (every tool call with its result code) |
| **E** Order | Draft or confirmed order: product, pack, quantity, billing price, line totals, total, confirmation status, distributor (mock OMS) integration status |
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

## 4. The ten demos

| # | Demo | Scenario | Retailer | Watch for | Expected result |
|---|---|---|---|---|---|
| 1 | Normal Hindi ordering | D01 | R039 Anand Stores | AI disclosure, identity, then permission before any history; Hindi read-back "20 पीस, ₹176 प्रति पीस = ₹3520" | Order confirmed: P001 × 20, ₹3,520; integration *pending* (mock OMS) |
| 2 | English conversation | D02 | R039 | The retailer asks for English; read-back "12 pieces at INR 176 each = INR 2112" | Order confirmed: P001 × 12, ₹2,112 |
| 3 | Hindi → English switch | CS05 | R039 | Turn 4 switches to English; the cart is kept; language history in the state | Order confirmed in English |
| 4 | Ambiguous Parachute SKU | CS12 | R039 | "Parachute small bottle" → *SKU & stock* shows `AMBIGUOUS` with candidates; one question; nothing added | Order confirmed: P002 (200 ml) × 10, ₹840 |
| 5 | Saffola Gold 10-litre | T08 | R039 | "10 litre" is not a pack: pack and packaging are asked, not assumed | Order confirmed with the pack the retailer chose |
| 6 | Out of stock | CS03 | R039 | The engine refuses the unavailable SKU; one in-stock alternative is offered | Order confirmed with the alternative |
| 7 | Quantity correction | CS04 | R039 | 10 → 15 after the read-back: the old read-back is voided and a fresh one is given | Order confirmed: P001 × 15 |
| 8 | Complaint | CS06 | R039 | Complaint recorded with a HIGH escalation; selling stops (*Exceptions*) | Call ended, outcome *Escalated* |
| 9 | Callback | CS02 | R039 | Busy retailer: a callback is queued for a person; no time is promised | Call ended, outcome *Callback requested* |
| 10 | Do-not-call | T05 | R001 | Blocked at start: no opening line, no speech, no model request | *Blocked before any speech or model request: workbook Do_Not_Call flag* |

All ten were run through the console in Chrome with a fake microphone. Voice turns were
recorded, uploaded as WAV and answered with playback (`frontend/scripts/e2e.mjs`, results
in `docs/screenshots/e2e_result.json`). Screenshots are in `docs/screenshots/`.
`backend/tests/test_api_demos.py` also plays every demo by text, fully by voice and mixed,
and checks the result is identical to the Phase 4 scenario runner's.

More scripted scenarios (all 19 workbook Call_Scenarios and the Phase 4 test cases) are
under **More scripted scenarios** in panel A.

## 5. LIVE mode (paid, optional)

LIVE mode uses the Anthropic API for the model and Sarvam for speech. **It has not been run
on the build machine; no credentials were available.**

```bash
ant auth login                       # or: export ANTHROPIC_API_KEY=...  (Claude Console)
export SARVAM_API_KEY=...            # from the Sarvam dashboard; never commit it
export MARICO_LIVE_MODE=1
cd backend && ../.venv/bin/python -m app.api.server
```

The server prints whether each credential is present, never its value. In the console:

1. Switch the mode to **LIVE** and select any contactable retailer. Scripts are not used.
2. Start the call and speak or type freely.
3. Choose the speech language (Hindi, English, Hinglish or Auto) before each utterance.

Without `SARVAM_API_KEY`, LIVE calls are text-only. Do-not-call requests and confirmed
orders persist across LIVE calls in a temporary copy of the database. To write to
`backend/var/marico.db`, set `MARICO_API_PERSIST=1`.

## 6. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| "Speak" is disabled | No call in progress, a turn is running, or LIVE without a Sarvam key (use text) |
| `MICROPHONE` error | Permission denied, or the page is not on localhost/HTTPS |
| `SCRIPT_MISMATCH` | SIMULATED text must be the scripted line; use **Send as text**, or LIVE mode |
| `TOO_MANY_CALLS` | End a call (8 can be active) |
| Console shows "Failed to fetch" | The API is not running on 127.0.0.1:8000 |
| Port already in use | Another process holds 8000 or 5173; stop it or change the port |
