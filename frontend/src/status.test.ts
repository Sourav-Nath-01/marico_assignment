import { describe, expect, it } from "vitest";
import type { Health, ProviderInfo, Transcription } from "./api";
import { audioBadge, autoStopSeconds, errorTitle, liveReadiness, microphoneErrorMessage, phaseLabel, providerBadge, transcriptBadge } from "./status";

const health = (live: Partial<Health["modes"]["LIVE"]> & { available: boolean }, ready = { llm: true, stt: true, tts: true }): Health => ({
  status: "ok",
  voice: "turn-based",
  modes: {
    SIMULATED: { available: true },
    LIVE: {
      enabled_by: "MARICO_LIVE_MODE=1",
      anthropic_credential_in_environment: ready.llm,
      anthropic_credential_resolvable: ready.llm,
      sarvam_api_key_configured: ready.stt,
      providers: {
        llm: { ready: ready.llm, provider: "anthropic", model: "claude-opus-5-5" },
        stt: { ready: ready.stt, provider: "sarvam", model: "saaras:v4" },
        tts: { ready: ready.tts, provider: "sarvam", model: "bulbul:v3" },
      },
      ...live,
    },
  },
  voice_limits: { max_audio_seconds: 30, min_audio_seconds: 0.3, max_audio_bytes: 2000000 },
});

describe("live readiness", () => {
  it("is off when the server does not offer LIVE calls", () => {
    const r = liveReadiness(health({ available: false }));
    expect(r.offered).toBe(false);
    expect(r.canStart).toBe(false);
    expect(r.problems.join(" ")).toMatch(/MARICO_LIVE_MODE=1/);
  });

  it("refuses to start without a model credential and says how to fix it", () => {
    const r = liveReadiness(health({ available: true }, { llm: false, stt: true, tts: true }));
    expect(r.offered).toBe(true);
    expect(r.canStart).toBe(false);
    expect(r.problems.join(" ")).toMatch(/ANTHROPIC_API_KEY/);
  });

  it("allows a text-only live call without a speech key, and says so", () => {
    const r = liveReadiness(health({ available: true }, { llm: true, stt: false, tts: false }));
    expect(r.canStart).toBe(true);
    expect(r.voiceIn).toBe(false);
    expect(r.problems.join(" ")).toMatch(/text only/);
  });

  it("has no problems when every provider is ready", () => {
    const r = liveReadiness(health({ available: true }));
    expect(r).toEqual({ offered: true, canStart: true, voiceIn: true, voiceOut: true, problems: [] });
  });

  it("is off before health has loaded", () => {
    expect(liveReadiness(null).offered).toBe(false);
  });
});

describe("provider and turn badges", () => {
  const provider = (p: Partial<ProviderInfo>): ProviderInfo => ({ role: "stt", label: "LIVE", provider: "sarvam", model: "saaras:v4", detail: "d", ...p });

  it("labels each provider independently", () => {
    expect(providerBadge(provider({}))).toMatchObject({ tone: "live", text: "Speech-to-text: LIVE · sarvam saaras:v4" });
    expect(providerBadge(provider({ role: "llm", label: "SIMULATED", provider: "scripted", model: "scripted" }))).toMatchObject({ tone: "sim", text: "LLM: SIMULATED" });
    expect(providerBadge(provider({ role: "tts", label: "UNAVAILABLE", provider: null, model: null }))).toMatchObject({ tone: "warn", text: "Text-to-speech: unavailable" });
    expect(providerBadge(provider({ role: "tts", label: "OFF", provider: null, model: null })).text).toBe("Text-to-speech: off");
  });

  const transcription = (t: Partial<Transcription>): Transcription => ({
    transcript: "x", selected_language: "Hindi", language: "Hindi", language_code: "hi-IN", language_probability: null, confidence: null,
    confidence_basis: "", low_confidence: false, provider: "sarvam", model: "saaras:v4", simulated: false, latency_ms: 1, audio_seconds: 1, audio_bytes: 100, ...t,
  });

  it("never calls a demo-script line recognised speech", () => {
    expect(transcriptBadge(transcription({ simulated: true, provider: "scripted", model: "scenario-script" }))).toEqual({ tone: "sim", text: "simulated STT · demo script line (not recognised)" });
    expect(transcriptBadge(transcription({}))).toEqual({ tone: "live", text: "recognised by sarvam saaras:v4" });
    expect(transcriptBadge(transcription({ confidence: 0.912 })).text).toBe("recognised by sarvam saaras:v4 · conf 0.91");
  });

  it("never calls a chime speech", () => {
    expect(audioBadge({ simulated: true, provider: "scripted", model: "chime", voice: "none" })).toEqual({ tone: "sim", text: "simulated chime — not speech" });
    expect(audioBadge({ simulated: false, provider: "sarvam", model: "bulbul:v3", voice: "shubh" })).toEqual({ tone: "live", text: "spoken · sarvam bulbul:v3 (shubh)" });
  });
});

describe("errors in plain words", () => {
  it("explains microphone failures", () => {
    expect(microphoneErrorMessage({ name: "NotAllowedError" })).toMatch(/permission was denied/);
    expect(microphoneErrorMessage({ name: "NotFoundError" })).toMatch(/No microphone/);
    expect(microphoneErrorMessage({ name: "NotReadableError" })).toMatch(/another application/);
    expect(microphoneErrorMessage(new Error("odd failure"))).toBe("odd failure");
    expect(microphoneErrorMessage({ name: "NotAllowedError" }, false)).toMatch(/secure page/);
  });

  it("titles provider and recording errors", () => {
    const e = (code: string) => ({ code, message: "m", retryable: false, text_fallback: true, details: {} });
    expect(errorTitle(e("STT_TIMEOUT"))).toBe("Speech recognition failed");
    expect(errorTitle(e("STT_AUTHENTICATION"))).toBe("Speech recognition failed");
    expect(errorTitle(e("TTS_SERVER_ERROR"))).toBe("Speech output failed");
    expect(errorTitle(e("LLM_NOT_CONFIGURED"))).toBe("Live model not configured");
    expect(errorTitle(e("AUDIO_TOO_SHORT"))).toBe("Recording not accepted");
    expect(errorTitle(e("UNSUPPORTED_MEDIA_TYPE"))).toBe("Recording not accepted");
    expect(errorTitle(e("MICROPHONE"))).toBe("Microphone unavailable");
    expect(errorTitle(e("SOMETHING_ELSE"))).toBe("Request failed");
  });
});

describe("recording and processing states", () => {
  const base = { recording: false, seconds: 0, limit: 25, busy: null, speaking: false, live: true, voiceTurn: true };

  it("shows each phase of a voice turn", () => {
    expect(phaseLabel({ ...base, recording: true, seconds: 3.4 })).toBe("Recording… 3 s of 25 s — press Stop & send when you finish");
    expect(phaseLabel({ ...base, busy: "turn" })).toBe("Processing: speech recognition → agent → speech…");
    expect(phaseLabel({ ...base, busy: "turn", live: false })).toBe("Processing (simulated providers)…");
    expect(phaseLabel({ ...base, busy: "turn", voiceTurn: false })).toBe("Agent thinking (live model)…");
    expect(phaseLabel({ ...base, speaking: true })).toBe("Agent speaking");
    expect(phaseLabel(base)).toBe("Agent idle");
  });

  it("stops recording with a margin under the server limit", () => {
    expect(autoStopSeconds(30)).toBe(25);
    expect(autoStopSeconds(undefined)).toBe(25);
    expect(autoStopSeconds(10)).toBe(5);
    expect(autoStopSeconds(3)).toBe(1);
  });
});
