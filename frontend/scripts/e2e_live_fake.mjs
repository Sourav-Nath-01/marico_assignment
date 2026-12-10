// Browser run of the LIVE code path against FAKE providers (headless Chrome, fake microphone).
//
// What is real: the console's microphone capture (Chrome's fake device feeds a tone into
// getUserMedia), the WAV encoder, the upload, the demo API in LIVE mode, the Sarvam adapters,
// the anthropic SDK and AnthropicProvider, the orchestrator, tools, order service and database,
// and <audio> playback in the page.
// What is NOT real: the providers. backend/tests/fake_provider_server.py stands in for Sarvam and
// Anthropic: its "speech-to-text" checks the uploaded WAV and answers with the demo script's next
// line; its "speech" is a tone. This run proves the plumbing, not recognition or voice quality.
//
// Start (from the repository root, three terminals):
//   1. cd backend && ../.venv/bin/python tests/fake_provider_server.py --port 8765 --scenario D01
//   2. cd backend && MARICO_LIVE_MODE=1 MARICO_API_PORT=8001 SARVAM_BASE_URL=http://127.0.0.1:8765 \
//        ANTHROPIC_BASE_URL=http://127.0.0.1:8765 SARVAM_API_KEY=<FAKE_SARVAM_KEY> \
//        ANTHROPIC_API_KEY=<FAKE_ANTHROPIC_KEY> ../.venv/bin/python -m app.api.server
//      (the fake keys are in backend/tests/voice_helpers.py; the console is served by the API after npm run build)
//   3. cd frontend && CHROME_PATH=/usr/bin/google-chrome node scripts/e2e_live_fake.mjs
// Output: a JSON summary on stdout; a screenshot in the OS temp folder (not in docs/: it shows LIVE
// badges for fake providers and must not be mistaken for a live demo).
import os from "node:os";
import path from "node:path";
import puppeteer from "puppeteer-core";

const BASE = process.env.CONSOLE_URL ?? "http://127.0.0.1:8001";
const FAKE = process.env.FAKE_PROVIDERS_URL ?? "http://127.0.0.1:8765";
const CHROME = process.env.CHROME_PATH ?? "/usr/bin/google-chrome";
const TURNS = Number(process.env.TURNS ?? 5);

const browser = await puppeteer.launch({
  executablePath: CHROME,
  headless: true,
  args: ["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream", "--autoplay-policy=no-user-gesture-required", "--window-size=1680,1050"],
  defaultViewport: { width: 1680, height: 1050 },
});
const page = await browser.newPage();
const errors = [];
page.on("console", (m) => m.type() === "error" && errors.push(m.text()));
page.on("pageerror", (e) => errors.push(String(e)));
const playback = [];
await page.exposeFunction("__played", (src) => playback.push(src.slice(0, 22)));
await page.evaluateOnNewDocument(() => {
  const original = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function () {
    window.__played(this.currentSrc || this.src || "");
    return original.call(this);
  };
});

const texts = (selector) => page.$$eval(selector, (els) => els.map((e) => e.textContent ?? ""));
const clickText = async (selector, text) => {
  for (const h of await page.$$(selector)) {
    if (((await h.evaluate((el) => el.textContent)) ?? "").includes(text)) return h.click();
  }
  throw new Error(`no ${selector} with ${JSON.stringify(text)}; alert: ${await page.evaluate(() => document.querySelector(".alert")?.textContent ?? "")}`);
};
const waitIdle = () =>
  page.waitForFunction(() => (document.querySelector(".speaking")?.getAttribute("data-busy") ?? "x") === "", { polling: 100, timeout: 30000 });
const agentCount = () => page.$$eval(".msg.agent", (els) => els.length);

try {
  await page.goto(BASE, { waitUntil: "domcontentloaded" });
  await page.waitForFunction(() => document.body.innerText.includes("Live LLM ready"), { polling: 100, timeout: 15000 });
  await clickText("button[role=radio]", "Live");
  await clickText("button", "Start live call");
  await page.waitForFunction(() => document.querySelectorAll(".msg.agent").length > 0 || document.querySelector(".alert"), { polling: 100, timeout: 20000 });
  await waitIdle();
  for (let turn = 1; turn <= TURNS; turn++) {
    const result = await page.evaluate(() => document.querySelector(".call-result")?.textContent ?? "");
    if (result) break;
    const before = await agentCount();
    await clickText("button.mic", "Speak");
    await page.waitForFunction(() => document.querySelector("button.mic.recording"), { polling: 100, timeout: 5000 });
    await new Promise((r) => setTimeout(r, 1500)); // "speak" for 1.5 s into the fake microphone
    await clickText("button.mic", "Stop & send");
    await page.waitForFunction((n) => document.querySelectorAll(".msg.agent").length > n || document.querySelector(".alert"), { polling: 100, timeout: 30000 }, before);
    await waitIdle();
    const alert = await page.$(".alert");
    if (alert) throw new Error(`turn ${turn}: ${await alert.evaluate((e) => e.textContent)}`);
  }
  const shotPath = path.join(os.tmpdir(), "marico_live_path_fake_providers.png");
  await page.screenshot({ path: shotPath, fullPage: true });
  const log = await (await fetch(`${FAKE}/__log`)).json();
  const summary = {
    note: "LIVE code path against FAKE providers: plumbing only, no real recognition or speech",
    call_result: await page.evaluate(() => document.querySelector(".call-result")?.textContent ?? ""),
    provider_badges: await texts(".providers .badge"),
    retailer_badges: [...new Set(await texts(".msg.retailer .badge"))],
    agent_badges: [...new Set(await texts(".msg.agent .badge"))],
    transcript_lines: (await texts(".msg.retailer .msg-text")).length,
    browser_playbacks: playback.length,
    playback_sources: [...new Set(playback)],
    uploads_received_by_fake_stt: log.speech_to_text.map((e) => ({ bytes: e.bytes, seconds: e.seconds, sample_rate: e.sample_rate, rms: e.rms, fields: e.fields })),
    rejected_uploads: log.rejected,
    model_requests: log.messages.length,
    speech_requests: log.text_to_speech.length,
    screenshot: shotPath,
    console_errors: errors,
  };
  console.log(JSON.stringify(summary, null, 2));
  if (errors.length) process.exitCode = 1;
} finally {
  await browser.close();
}
