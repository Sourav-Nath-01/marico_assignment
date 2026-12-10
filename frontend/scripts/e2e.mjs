// End-to-end run of the console in a real browser (headless Chrome), SIMULATED providers.
//
// Chrome's fake microphone (--use-fake-device-for-media-stream) feeds a test tone into the
// page's real recording code: getUserMedia -> WAV encoder -> POST /turn/audio -> scripted
// speech-to-text -> Phase 4 orchestrator -> scripted speech output -> <audio> playback.
// Screenshots go to docs/screenshots/ (or E2E_SCREENSHOT_DIR, to check the console without
// replacing the committed screenshots). Needs both servers running:
//   backend:  python -m app.api.server      frontend:  npm run dev
// Usage: CHROME_PATH=/usr/bin/google-chrome npm run e2e
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import puppeteer from "puppeteer-core";

const BASE = process.env.CONSOLE_URL ?? "http://127.0.0.1:5173";
const CHROME = process.env.CHROME_PATH ?? "/usr/bin/google-chrome";
const OUT = process.env.E2E_SCREENSHOT_DIR || path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../docs/screenshots");

const browser = await puppeteer.launch({
  executablePath: CHROME,
  headless: true,
  args: ["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream", "--autoplay-policy=no-user-gesture-required",
    "--window-size=1680,1050", "--lang=en-IN"],
  defaultViewport: { width: 1680, height: 1050 },
});
const page = await browser.newPage();
const errors = [];
const uploads = [];
page.on("console", (m) => m.type() === "error" && errors.push(m.text()));
page.on("pageerror", (e) => errors.push(String(e)));
page.on("request", (r) => {
  if (r.url().includes("/turn/audio")) uploads.push({ method: r.method(), contentType: r.headers()["content-type"] ?? "" });
});
const playback = [];
await page.exposeFunction("__played", (src) => playback.push(src.slice(0, 30)));
await page.evaluateOnNewDocument(() => {
  const original = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function () {
    window.__played(this.currentSrc || this.src || "");
    return original.call(this);
  };
});

const clickText = async (selector, text) => {
  const handles = await page.$$(selector);
  for (const h of handles) {
    const t = await h.evaluate((el) => el.textContent ?? "");
    if (t.includes(text)) {
      await h.click();
      return;
    }
  }
  const seen = await Promise.all(handles.map((h) => h.evaluate((el) => el.textContent ?? "")));
  const alertText = await page.evaluate(() => document.querySelector(".alert")?.textContent ?? "");
  throw new Error(`no ${selector} containing ${JSON.stringify(text)}; saw ${JSON.stringify(seen)}; alert ${JSON.stringify(alertText)}`);
};
const agentCount = () => page.$$eval(".msg.agent", (els) => els.length);
// Idle = no request in flight (the call panel's status element carries data-busy="" when idle).
const waitIdle = () =>
  page.waitForFunction(() => (document.querySelector(".speaking")?.getAttribute("data-busy") ?? "") === "" && !document.body.innerText.includes("Starting…"), { polling: 100, timeout: 20000 });
const shot = async (name) => {
  await page.screenshot({ path: path.join(OUT, `${name}.png`), fullPage: true });
  console.log(`  screenshot ${path.join(OUT, `${name}.png`)}`);
};
const turns = [];
const openTab = (name) => page.$$eval(".tabs button", (bs, n) => bs.find((b) => b.textContent === n)?.click(), name);
// A screenshot must show what its name says: fail the run instead of keeping a misleading picture.
const expectText = async (what, ...needles) => {
  const body = await page.evaluate(() => document.body.innerText);
  const missing = needles.filter((n) => !body.includes(n));
  if (missing.length) throw new Error(`${what}: page does not show ${JSON.stringify(missing)}`);
};

async function runDemo(number, { voiceTurns = [], shots = {} } = {}) {
  await page.goto(BASE, { waitUntil: "domcontentloaded" });
  await page.waitForSelector(".demo-item");
  const items = await page.$$(".demo-item");
  await items[number - 1].click();
  await clickText("button", "Start simulated call");
  await page.waitForFunction(() => document.querySelectorAll(".msg.agent").length > 0 || document.querySelector(".call-result"), { polling: 100, timeout: 20000 });
  await waitIdle();
  let turn = 0;
  while (true) {
    const next = await page.$(".script-box button");
    if (!next) break;
    const disabled = await next.evaluate((b) => b.disabled);
    if (disabled) break;
    turn += 1;
    const before = await agentCount();
    const started = Date.now();
    if (voiceTurns.includes(turn)) {
      await clickText("button.mic", "Speak");
      await page.waitForFunction(() => document.querySelector("button.mic.recording"), { polling: 100, timeout: 5000 });
      await new Promise((r) => setTimeout(r, 1500)); // "speak" for 1.5 s (fake microphone tone)
      await clickText("button.mic", "Stop & send");
    } else {
      await next.click();
    }
    await page.waitForFunction((n) => document.querySelectorAll(".msg.agent").length > n || document.querySelector(".alert"), { polling: 100, timeout: 20000 }, before);
    await waitIdle();
    const alert = await page.$(".alert");
    if (alert) throw new Error(`demo ${number} turn ${turn}: ${await alert.evaluate((e) => e.textContent)}`);
    turns.push({ demo: number, turn, channel: voiceTurns.includes(turn) ? "voice" : "text", browser_ms: Date.now() - started });
    const wanted = shots[turn];
    if (wanted) {
      if (typeof wanted === "string") await shot(wanted);
      else {
        if (wanted.tab) await openTab(wanted.tab);
        if (wanted.expect) await expectText(wanted.name, ...wanted.expect);
        await shot(wanted.name);
      }
    }
  }
  return page.evaluate(() => document.querySelector(".call-result")?.textContent ?? "");
}

await mkdir(OUT, { recursive: true });
const results = {};
console.log("dashboard (demo 1 selected, before the call)");
await page.goto(BASE, { waitUntil: "domcontentloaded" });
await page.waitForSelector(".demo-item");
await (await page.$$(".demo-item"))[0].click();
await expectText("00_dashboard", "SIMULATED providers", "Anand Stores");
await shot("00_dashboard");
console.log("demo 1 (Hindi order; turns 1, 3 and 5 spoken through the browser microphone)");
results.d1 = await runDemo(1, { voiceTurns: [1, 3, 5], shots: { 3: "01_hindi_readback", 4: "02_hindi_confirmed" } });
await openTab("Context");
await shot("03_hindi_context");
await page.$eval("details.record", (d) => { d.open = true; });
await expectText("16_order_record_json", "ORDER_CONFIRMED", "PENDING", "not delivered");
await shot("16_order_record_json");
console.log("demo 2 (English)");
results.d2 = await runDemo(2, { voiceTurns: [2, 4], shots: { 3: "04_english_readback" } });
console.log("demo 4 (ambiguous Parachute SKU)");
results.d4 = await runDemo(4, { voiceTurns: [3], shots: { 3: "05_ambiguous_sku" } });
console.log("demo 5 (Saffola Gold 10 litre)");
results.d5 = await runDemo(5, { shots: { 3: "06_saffola_gold_ambiguity" } });
console.log("demo 6 (out of stock)");
results.d6 = await runDemo(6, { shots: { 3: "07_out_of_stock" } });
console.log("demo 7 (quantity correction)");
results.d7 = await runDemo(7, { voiceTurns: [4], shots: { 4: "08_quantity_correction" } });
console.log("demo 8 (complaint)");
results.d8 = await runDemo(8, { shots: { 3: "09_complaint" } });
console.log("demo 9 (callback)");
results.d9 = await runDemo(9, { shots: { 2: "10_callback" } });
console.log("demo 3 (language switch)");
results.d3 = await runDemo(3, { voiceTurns: [4], shots: { 5: "11_language_switch" } });
console.log("demo 10 (R001 do-not-call)");
results.d10 = await runDemo(10);
await shot("12_dnc_blocked");
console.log("demo 11 (recommendation from purchase history)");
results.d11 = await runDemo(11, { voiceTurns: [3], shots: { 2: { name: "13_recommendation", tab: "Recs", expect: ["Saffola Oats"] } } });
console.log("demo 12 (cross-sell accepted, R063)");
results.d12 = await runDemo(12, { shots: { 4: { name: "14_cross_sell", expect: ["Saffola Oats", "Parachute"] } } });
console.log("demo 13 (declines today, agrees to a callback)");
results.d13 = await runDemo(13, { voiceTurns: [4], shots: { 4: { name: "15_callback_declines_today", expect: ["allback"] } } });

await writeFile(path.join(OUT, "e2e_result.json"), JSON.stringify({ results, turns, uploads, playback_count: playback.length, playback_sample: playback.slice(0, 3), errors }, null, 2));
console.log(JSON.stringify({ results, voice_uploads: uploads.length, upload_types: [...new Set(uploads.map((u) => u.contentType.split(";")[0]))], playbacks: playback.length, console_errors: errors }, null, 2));
await browser.close();
if (errors.length) process.exitCode = 1;
