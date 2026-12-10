# Voice architecture (Phase 5)

Phase 5 puts the Phase 4 agent behind a small FastAPI service and a browser console, and
adds **turn-based voice**. The retailer presses *Speak*, says one utterance and presses
*Stop & send*. The backend transcribes it, the agent answers through the same orchestrator,
tools and engines as the text channel, and the reply is spoken back. It is **not
telephony**: there is no phone line, no dialler, no streaming audio and no full-duplex
conversation. Text input works at every step, including after any audio failure.

**Status (2026-12-10).**
* **SIMULATED mode** (scripted model, speech-to-text and text-to-speech) has been tested
  end to end in a real browser with a fake microphone (`frontend/scripts/e2e.mjs`) and by
  the backend test suite.
* **LIVE mode** (Anthropic Claude, Sarvam Saaras and Bulbul) was run with real
  credentials on 2026-12-10: six calls in Chrome with a real microphone, 35 voice turns,
  three confirmed orders, and every Anthropic and Sarvam request answered (section 9c).
  Before that, its code path had been run end to end only against fake providers
  (section 9a).
* Six calls are a small sample. Recognition accuracy across speakers and noise, Hinglish
  pronunciation, and latency and cost at volume are **not** measured.

## 1. Request path

```
Browser (React console)                       FastAPI (backend/app/api)                    Phase 1-4 backend
-----------------------                       --------------------------                   -----------------
getUserMedia -> AudioContext                  POST /api/calls/{id}/turn/audio
 -> 16 kHz mono 16-bit WAV (in memory)  --->    read upload in memory (<= 2 MB), close it
                                               validate_audio: type, signature, WAV header,
                                                 duration 0.3-30 s, silence
                                               speech-to-text (Sarvam Saaras / scripted)
                                               unsupported language? -> explain, stop here
                                               CallAgent.handle_turn(transcript, confidence) -> tools -> engines -> SQLite
                                               text-to-speech (Sarvam Bulbul / scripted)
JSON: transcript, reply, base64 WAV,    <---   turn response + full call state
state  -> <audio> playback
```

Text turns (`POST /turn/text`) skip the first two steps. Both channels call the same
`CallAgent.handle_turn`, so the cart, read-back, confirmation, call records and safety
guards are shared. A call can switch between voice and text at any turn.
`tests/test_api_demos.py` replays every scenario through the API, by text, by voice and
mixed. It checks that the replies, the final state, the outcome and the order are
identical to the Phase 4 scenario runner's, apart from the generated order IDs.

| Layer | Files | Responsibility |
|---|---|---|
| Console | `frontend/src/App.tsx`, `src/audio/recorder.ts`, `src/audio/wav.ts` | Record one utterance and encode it as WAV; play replies; stop playback (barge-in); fall back to text |
| Routes | `backend/app/api/app.py` | HTTP only: validation, size limit, error format, CORS. No SQL, no business decisions |
| Call manager | `backend/app/api/calls.py` | Sessions, providers per call, locking, the agent thread, audio-turn flow, latency |
| State view | `backend/app/api/state.py` | The console's view of a call, built from the session and services; never the token, prompts or audio |
| Speech adapters | `backend/app/voice/sarvam.py`, `speech.py` | `SpeechToText` / `TextToSpeech` protocols; Sarvam REST client with timeouts, retries and error mapping |
| Scripted speech | `backend/app/voice/scripted.py` | SIMULATED stand-ins, labelled as such |
| Audio checks | `backend/app/voice/audio.py` | Content type, signature, WAV parsing, limits, silence |
| Settings | `backend/app/settings.py`, `app/voice/settings.py`, `app/agent/settings.py`, `app/api/settings.py` | Every tunable variable, validated at startup, with every problem reported at once (`python -m app.settings`); key presence only |

## 2. Sessions and concurrency

* Each call has a `CallHandle` with its own `CallAgent` (session, history, order, records),
  its own providers and its own lock. Call IDs come from the Phase 4 call records.
* A second turn while one is running returns **409 `TURN_IN_PROGRESS`**; nothing is queued
  or merged.
* All SQLite work runs on one dedicated worker thread, because SQLite connections stay on
  the thread that opened them. Speech requests run on the request thread, so a slow
  provider does not hold the database.
* At most 8 calls are active at once (429 `TOO_MANY_CALLS`; `MARICO_API_MAX_ACTIVE_CALLS`).
  Idle calls are ended after 30 minutes (`MARICO_API_IDLE_TIMEOUT_SECONDS`).
* **SIMULATED** calls each run on a private copy of the demo database, deleted when the
  call ends. Every scripted demo therefore starts from the same data and behaves exactly
  as tested.
* **LIVE** calls share one database, so stock reservations and do-not-call requests carry
  over between calls. By default this is a temporary copy of `backend/var/marico.db` made
  at startup; `MARICO_API_PERSIST=1` uses the working database itself.

## 3. Languages

Voice is offered only where both directions have a defined, documented configuration:

| Selection | Saaras request | Transcript | Bulbul voice |
|---|---|---|---|
| Hindi | `language_code=hi-IN`, `mode=transcribe` | Devanagari | `hi-IN` |
| English | `language_code=en-IN`, `mode=transcribe` | Latin | `en-IN` |
| Hinglish | `language_code=hi-IN`, `mode=translit` | Hindi speech in Latin script | `hi-IN` by default (`SARVAM_HINGLISH_TTS_LANGUAGE`); pronunciation of romanised Hindi unverified |
| Auto | `language_code=unknown` (detection) | as spoken | accepted only if detected as `hi-IN` or `en-IN` |

The console's speech-language selector defaults to the call language and can be changed
per utterance; the agent's reply language follows the Phase 4 language rules.

**Unsupported languages are never switched silently.**
* A selection other than the four above is refused (422 `UNSUPPORTED_SPEECH_LANGUAGE`)
  before any provider request, and the console offers text.
* If *Auto* detects another language (for example `ta-IN`), the transcript is shown but
  **not passed to the agent**. The retailer hears, in the call language, that the call can
  continue in Hindi, English or Hinglish, or that a colleague can call back.
* If the conversation moves to a language without a verified voice (the text agent can
  reply in, for example, Tamil), the reply is shown as text only. The turn carries a
  `TTS_UNSUPPORTED_LANGUAGE` notice that offers Hindi, English or Hinglish, or a callback.
* When a voice call starts for a retailer whose preferred language has no verified voice,
  the console shows that limitation up front.

**Coverage.** In the dataset, 30 of 100 retailers prefer Hindi, and their calls can be
voiced in their preferred language. The other 70 prefer Tamil (15), Gujarati, Marathi,
Telugu (10 each), Kannada, Malayalam, Bengali, Odia or Assamese (5 each). They can be
served by voice only if they choose Hindi or English. Sarvam documents more languages,
but none has been tested here, so **10-language voice support is not claimed**.

## 4. Transcript confidence

Saaras returns a transcript, a detected `language_code` and, only under auto-detection, a
`language_probability`. **It returns no transcript confidence.** The adapter therefore
reports:

| Case | `confidence` | Basis shown |
|---|---|---|
| Empty transcript | 0.0 | empty transcript |
| `Auto` selection | `language_probability` | language-identification probability (a proxy, not word accuracy) |
| Fixed language | `None` | provider gives no confidence |

The value goes to the Phase 4 agent as `transcript_confidence`. Below 0.6
(`MARICO_AGENT_LOW_CONFIDENCE`), order changes are refused for that turn
(`LOW_TRANSCRIPT_CONFIDENCE`) and the agent asks again; the console marks the turn.
Where confidence is `None`, Phase 4's domain checks remain the guard. An unknown or
ambiguous product is clarified, never guessed (`AMBIGUOUS`, `NOT_FOUND`). A vague or
out-of-range quantity is clarified. Box and carton quantities need confirmation. Stock is
always checked. Nothing is ordered without the read-back and an explicit confirmation.
The original transcript is shown and stored in the turn unchanged.

## 5. Audio formats and limits

* **Recording (console):** Web Audio capture, resampled in the browser to 16 kHz mono
  16-bit PCM WAV, which Sarvam recommends. It stops by itself 5 s before the server's
  maximum duration, which `/health` reports (25 s by default). The page must be served
  over HTTPS or from localhost, or the browser refuses the microphone. The console says so
  instead of failing silently.
* **Upload:** field `audio` (multipart), optional `language`. Accepted types are
  `audio/wav` (and its aliases), `audio/webm`, `audio/ogg`, `audio/mpeg` and `audio/mp4`.
  The bytes must match the declared type's signature.

| Check | Limit | Error |
|---|---|---|
| Size | 2 MB (`MARICO_VOICE_MAX_AUDIO_BYTES`) | 413 `AUDIO_TOO_LARGE` |
| Type | list above | 415 `UNSUPPORTED_MEDIA_TYPE` |
| Signature | must match the type | 415 `CONTENT_MISMATCH` |
| Empty or corrupt | - | 422 `EMPTY_AUDIO` / `UNREADABLE_AUDIO` |
| Duration (WAV) | 0.3-30 s (Saaras REST maximum is 30 s) | 422 `AUDIO_TOO_SHORT` / `AUDIO_TOO_LONG` |
| Silence (WAV RMS ≤ 30) | - | turn status `NO_SPEECH`; no provider request |

* **Replies:** Bulbul WAV at 22,050 Hz, returned base64 in the JSON response. Text over
  2,500 characters is split at sentence boundaries and the WAVs are joined.

## 6. Failures, retries and text fallback

* **Client limits:** a 20 s read timeout and a 5 s connect timeout; at most 2 retries with
  exponential backoff (0.5 s, then 1 s).
* **Retried:** only timeouts, connection errors, 429 and 5xx.
* **Not retried:** 400, 422, 401 and 403.
* **Error handling:**
  * The key is redacted from every error message.
  * Logs carry the request ID, status, latency and attempts only: never the key, the
    audio or the transcript.

| Failure | HTTP / code | Effect on the call |
|---|---|---|
| STT timeout after retries | 504 `STT_TIMEOUT` | none. `text_fallback: true`; the console keeps the call and offers text |
| STT 5xx / connection | 502 `STT_SERVER_ERROR` / `STT_CONNECTION` | none (as above) |
| STT 429 | 503 `STT_RATE_LIMITED` | none (as above) |
| STT 401/403 | 502 `STT_AUTHENTICATION` | none (as above) |
| No Sarvam key (LIVE) | 409 `VOICE_INPUT_UNAVAILABLE` | voice input off; text works |
| No Anthropic credential, or an unreadable SDK profile (LIVE) | 503 `LLM_NOT_CONFIGURED` at call start, with `fallback_mode: SIMULATED` | no call is started and no speech request is made; SIMULATED calls still work |
| A scripted speech provider configured for a LIVE call | 500 `SIMULATED_PROVIDER_IN_LIVE_MODE` | the call is refused |
| TTS failure of any kind | turn **succeeds**; `audio_error` set | reply shown as text |
| LLM failure | turn succeeds with the Phase 4 safe reply | nothing changed; notice shown |

A failed audio turn changes nothing in the conversation. The tests check that the turn
count, script position and cart are unchanged, and that the next text or voice turn
continues the same call.

## 7. Privacy and secrets

* **Audio** is read into memory, validated, sent to speech-to-text and dropped. It is never
  written to disk, a database or a log. The test uploads a 1.4 MB recording, which is larger
  than the server's in-memory upload buffer, and then searches every file the server wrote
  for the recording's bytes. The agent's reply audio is sent to the browser once and not
  kept; the call state holds only its metadata.
* **Credentials** (`ANTHROPIC_API_KEY` or `ant auth login`; `SARVAM_API_KEY`) are read from
  the environment at request time. The server and `/health` report only *whether* each is
  present.
* **The call state** never contains the confirmation token, the system prompt, tool-result
  instructions or audio bytes.

## 8. Do-not-call

`POST /api/calls/start` asks the Phase 4 call records whether the retailer may be
contacted. A blocked retailer (the workbook `Do_Not_Call` flag or a recorded request) gets
a `BLOCKED` call with its reasons. This happens **before** any speech-to-text, model or
text-to-speech request; even the opening line is not spoken. Further turns return 409
`CALL_BLOCKED`. Tests check this with request-counting fakes in both modes. A do-not-call
request made during a LIVE call blocks the next LIVE call to that retailer.

## 9. SIMULATED and LIVE modes

| | SIMULATED (default) | LIVE |
|---|---|---|
| Enabled by | always | `MARICO_LIVE_MODE=1` + credentials |
| Model | the scenario's scripted responses | Anthropic Messages API (`MARICO_AGENT_MODEL`, default `claude-opus-5-5`) |
| Speech-to-text | returns the script's next line; **the recording is validated, not transcribed** | Sarvam Saaras v4 |
| Text-to-speech | a two-note chime, **no synthesised voice** | Sarvam Bulbul v3 |
| Retailer input | the script's lines (typed or spoken) | anything |
| Database | private copy per call | shared demo database |
| Cost | none | paid per request |

Every provider is labelled SIMULATED, LIVE, UNAVAILABLE or OFF in the API and the
console, and the label comes from the provider object itself, not from the call mode.
Simulated output is never presented as provider output:
* a scripted transcript is marked "simulated STT · demo script line (not recognised)";
* the chime is marked "simulated chime — not speech".

**Mode separation:**
* A LIVE call never falls back to a scripted model or to scripted speech.
* Without a credential the call is refused (503 `LLM_NOT_CONFIGURED`), and the console
  offers SIMULATED or text.
* If Saaras fails, the turn fails with an error and the console offers text. No script
  line is substituted.
* `tests/test_live_voice_path.py` checks each of these.

Automated tests make no paid requests. `tests/test_live_providers.py` runs only with
`MARICO_RUN_LIVE_TESTS=1` and keys present.

### 9a. What has been verified, and how

| Path | How it was checked | What it proves | What it does not prove |
|---|---|---|---|
| SIMULATED, browser | `frontend/scripts/e2e.mjs`: headless Chrome, fake microphone, all 13 demos (2026-12-09; screenshots in `docs/screenshots/`) | console, recording, upload, orchestrator, tools, orders, playback | recognition or synthesis (none happens) |
| LIVE adapters and SDK, API level | `backend/tests/test_live_voice_path.py`: the real `anthropic` SDK over a mock HTTP transport and the real Sarvam adapter against a fake server, D01 voiced for five turns | request construction, including the Bearer credential, model, prompt caching, effort, strict tools and multipart STT fields; the transcript taken from the STT response; the reply audio taken from the TTS response; order invariants; no audio, transcript or key in logs; DNC before any request; no scripted fallback | that Anthropic or Sarvam accept these requests |
| LIVE, browser | `frontend/scripts/e2e_live_fake.mjs` with `backend/tests/fake_provider_server.py`: the API in LIVE mode, base URLs pointed at a local fake, Chrome's fake microphone | five recorded WAVs (16 kHz, about 1.5 s, non-silent) reached the STT endpoint; 14 model requests; six reply WAVs played in the page; the order was confirmed (₹3,520) | the fake answers with the demo script's next line and a tone. **No speech was recognised and no voice was synthesised** |
| LIVE, real providers | six calls with real credentials and a real microphone, 2026-12-10 (section 9c) | Saaras transcribed real speech, Claude answered through the tools, Bulbul synthesised the replies, three orders were confirmed | accuracy, voice quality and cost at volume; Hinglish pronunciation; the surprise scenarios not exercised in that run |

### 9b. Verifying LIVE voice with real credentials

Run this on a machine where you are allowed to spend on both providers. Each turn makes one
Saaras request, one or more Claude requests (up to five in the fake D01 run) and one
Bulbul request.

1. Set `ANTHROPIC_API_KEY` (or run `ant auth login`) and `SARVAM_API_KEY` in your shell,
   not in a file in the repository, and set `MARICO_LIVE_MODE=1`.
2. Run `python -m app.settings` from `backend/`. It must list no problems and show both
   credentials as present. It prints presence only, never the keys.
3. Start the API (`python -m app.api.server`) and open the console on `http://127.0.0.1:8000`
   (localhost, so the microphone is allowed). The header must read *Live LLM ready* and
   *Live voice ready*.
4. Choose *Live*, pick a test retailer such as R039 and start the call. Never call a real
   retailer's number; this console does not dial anyone.
5. Speak a real order, for example "Parachute 500 ml, bees piece". Check each of these:
   * the retailer bubble is badged *recognised by sarvam saaras:v4*;
   * the text is what you said;
   * the agent's reply is audible speech, badged *spoken · sarvam bulbul:v3*;
   * the provider badges all read LIVE.
6. Continue to a read-back and say "haan, confirm". The order panel must show the order as
   confirmed.
7. Repeat once in English and once in Hinglish. Then try a non-supported language with
   *Auto*: it must be refused without being passed to the agent.

LIVE voice can be described as working only after steps 5 and 6 have been seen and heard.

### 9c. Live run with real credentials, 2026-12-10

Six calls were made in Chrome on `http://127.0.0.1:8000` with a real microphone,
`MARICO_LIVE_MODE=1`, `claude-opus-5-5` (effort `low`), Saaras v4 and Bulbul v3 (voice
`shubh`), on a temporary copy of the database (`MARICO_API_PERSIST=0`). The figures come
from the server log and `GET /api/metrics/latency` of that run. The log holds request IDs,
tool result codes and token counts; it holds no transcript, audio or key. It shows every
step on the server; that the replies were heard is the tester's observation, which a log
cannot record.

| Call | Retailer, language | Voice turns | Claude requests | Outcome | What it exercised |
|---|---|---|---|---|---|
| 1 | R039, Hindi | 6 | 14 | `ORDER_CONFIRMED` | identity, permission, recommendations, offer accepted, cross-sell declined, read-back, confirmation |
| 2 | R039, Hindi | 11 | 23 | `ORDER_CONFIRMED` | an ambiguous product name (`AMBIGUOUS`) and an unclear quantity (`QUANTITY_UNCLEAR`), both resolved by asking; two order lines |
| 3 | R039, Hindi | 10 | 22 | `ORDER_CONFIRMED` | a product not in the catalogue (`NOT_FOUND`) and a quantity change (`LINE_UPDATED`) |
| 4 | R039, Hindi | 4 | 9 | `DO_NOT_CALL_REQUESTED` | a complaint recorded and escalated, then a do-not-call request |
| 5 | R005, English | 4 | 7 | `ESCALATED` | a complaint recorded and escalated |
| 6 | R005, English | 0 | 0 | `ENDED_WITHOUT_CLOSING` | ended before the first turn |

* **Provider requests.** 35 Saaras requests, 41 Bulbul requests (35 replies and 6
  openings) and 75 Claude requests, all HTTP 200 at the first attempt. No fallback reply
  was used, and every response was served by `claude-opus-5-5`.
* **One tool call refused.** In call 4, after the do-not-call request, the model also
  called `end_call`, which is not allowed in the `DO_NOT_CALL` state
  (`TOOL_NOT_ALLOWED_IN_STATE`). The call still ended with the do-not-call outcome.
* **Latency per voice turn** (35 turns):

  | Stage | p50 | p95 |
  |---|---|---|
  | Speech-to-text | 465 ms | 1,022 ms |
  | Model (all requests of the turn) | 4,338 ms | 7,429 ms |
  | Text-to-speech | 5,376 ms | 9,655 ms |
  | Whole turn, server side | 11,386 ms | 15,438 ms |

  A single Claude request took 2,006 ms at p50 (maximum 9,756 ms). Text-to-speech is the
  largest stage.
* **Tokens** (the `usage` of all 75 responses): 836,017 read from the prompt cache,
  72,183 written to it, 150 uncached input and 7,421 output. 92.0% of all input was read
  from the cache. At the prices in `submission/D_business_impact.md` §5 that is about
  US$0.68 (₹63) for the five calls with turns: an estimate from logged usage, not a
  billed amount.
* **Problems the first live attempts found.**
  * Every Claude request was rejected with HTTP 400 because the account had no credit.
    The console showed only `BAD_REQUEST`; the log now records the API's own error type
    and message (`app/agent/anthropic_provider.py`).
  * The request marked all 25 tools `strict`, above the API's documented limit of 20
    strict tools per request. Only the 19 tools that take arguments are strict now
    (`app/agent/tools.py`; `tests/test_agent_tools.py` checks the limits). Whether this
    alone would have caused a rejection was not observed, because the credit check
    answered first.
* **Not shown by this run.** Recognition accuracy, voice quality, Hinglish, the surprise
  scenarios it did not exercise (a Hindi-to-English switch, an out-of-stock product,
  "boxes", a refusal with a callback), and behaviour at volume.

## 10. Latency

Each turn records `stt_ms`, `llm_ms` (time inside model requests), `agent_ms` (the whole
orchestrator turn, including tools and database), `tts_ms` and `total_ms`.
`GET /api/metrics/latency` reports p50 per stage, and p95 once there are at least 20
measurements. SIMULATED timings measure only the backend's own overhead.

**Measured, SIMULATED, 2026-12-09:** the HTTP benchmark covered all 30 scenarios (the ten
demos alternating voice and text), 145 turns in total. Server-side `total_ms` was p50
13 ms and p95 38 ms. HTTP round trips were p50 18 ms and p95 44 ms for text (121 turns),
and p50 24 ms and p95 51 ms for voice (24 turns). **Measured, LIVE, 2026-12-10:** 35 voice
turns with real Saaras, Claude and Bulbul took p50 11.4 s and p95 15.4 s per turn on the
server, mostly text-to-speech and the model (section 9c).

## 11. This demo vs production telephony

| Concern | This demo | Production |
|---|---|---|
| Channel | browser microphone, one utterance per turn | PSTN/SIP calls via a telephony provider (outbound dialler, number masking, call recording only with consent) |
| Audio | 16 kHz WAV upload; REST STT and TTS | 8 kHz telephony audio, streaming STT and TTS over WebSocket, voice-activity detection, end-of-turn detection |
| Turn-taking | press to talk; a reply plays after the whole turn | full duplex: barge-in while the agent speaks, interruption handling, backchannels |
| Latency | several seconds per LIVE turn expected | sub-second first audio (streaming, response caching, smaller models for simple turns) |
| Sessions | in-process, single server, 8 calls | durable session store, horizontal scaling, queues |
| Compliance | DNC and calling-window data from the workbook and call records | the same checks plus national DND registry scrubbing, calling-hour rules and consent records |
| Languages | Hindi, English, Hinglish | each additional language tested end to end (STT, TTS, templates, read-back) before launch |
| Orders | mock OMS outbox | distributor OMS integration with acknowledgements |

The agent, tools, engines and call records would not change. Only the channel in front of
`CallAgent.handle_turn` would be replaced.

## 12. Known limitations

* LIVE mode has not been run against the real Anthropic or Sarvam APIs. The request and
  response shapes follow the providers' documentation (read 2026-12-08) and the installed
  SDK. They have been tested only against fakes, including one browser run (section 9a).
* Saaras gives no transcript confidence. With a fixed language the low-confidence guard
  cannot trigger, and the domain checks are the guard.
* Hinglish replies are voiced with the Hindi voice. Pronunciation of romanised Hindi has
  not been checked.
* SIMULATED speech-to-text does not listen. It returns the script's next line, so what you
  say into the microphone does not matter in SIMULATED mode.
* Silence detection is a simple RMS threshold on WAV. Other containers are passed to the
  provider unchecked for silence and duration.
* One server process; sessions are lost on restart. CORS allows only the local console
  origins.
