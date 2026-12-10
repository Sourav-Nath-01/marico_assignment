// Pure helpers for what the console tells the user about providers, recording and errors.
// Kept free of React so they are unit-tested directly (status.test.ts).

import type { AgentAudio, ErrorBody, Health, ProviderInfo, Transcription } from "./api";
import type { Tone } from "./components/ui";

export interface LiveReadiness {
  offered: boolean; // MARICO_LIVE_MODE=1 on the server
  canStart: boolean; // a LIVE call would start (the model has a credential)
  voiceIn: boolean; // live speech recognition (Sarvam)
  voiceOut: boolean; // live speech output (Sarvam)
  problems: string[]; // readable reasons, shown before a LIVE call is started
}

/** What a LIVE call could do now, from /health (presence of credentials only; never values). */
export function liveReadiness(health: Health | null): LiveReadiness {
  const live = health?.modes.LIVE;
  if (!live?.available) {
    return { offered: false, canStart: false, voiceIn: false, voiceOut: false, problems: ["Live mode is off: start the API with MARICO_LIVE_MODE=1 and provider credentials."] };
  }
  const providers = live.providers;
  const llm = providers?.llm.ready ?? live.anthropic_credential_resolvable ?? live.anthropic_credential_in_environment;
  const stt = providers?.stt.ready ?? live.sarvam_api_key_configured;
  const tts = providers?.tts.ready ?? live.sarvam_api_key_configured;
  const problems: string[] = [];
  if (!llm) problems.push("No Anthropic credential was found: set ANTHROPIC_API_KEY (or run `ant auth login`) and restart the API. Live calls are refused until then.");
  if (!stt || !tts) problems.push("SARVAM_API_KEY is not set: a live call is text only (no speech recognition, no spoken replies).");
  return { offered: true, canStart: llm, voiceIn: stt, voiceOut: tts, problems };
}

/** The badge for one provider of the current call: what actually answers, and whether it is real. */
export function providerBadge(p: ProviderInfo): { tone: Tone; text: string; title: string } {
  const role = { llm: "LLM", stt: "Speech-to-text", tts: "Text-to-speech" }[p.role];
  const tone: Tone = p.label === "LIVE" ? "live" : p.label === "SIMULATED" ? "sim" : "warn";
  const what =
    p.label === "LIVE" ? `LIVE · ${p.provider} ${p.model ?? ""}`.trim() : p.label === "SIMULATED" ? "SIMULATED" : p.label === "OFF" ? "off" : "unavailable";
  return { tone, text: `${role}: ${what}`, title: p.detail };
}

/** Badge text for a retailer turn's transcript: never call a script line "recognised". */
export function transcriptBadge(t: Transcription): { tone: Tone; text: string } {
  if (t.simulated) return { tone: "sim", text: "simulated STT · demo script line (not recognised)" };
  const confidence = t.confidence !== null ? ` · conf ${t.confidence.toFixed(2)}` : "";
  return { tone: "live", text: `recognised by ${t.provider} ${t.model}${confidence}` };
}

/** Badge text for an agent reply's audio: a chime is never called speech. */
export function audioBadge(a: Pick<AgentAudio, "simulated" | "provider" | "model" | "voice">): { tone: Tone; text: string } {
  if (a.simulated) return { tone: "sim", text: "simulated chime — not speech" };
  return { tone: "live", text: `spoken · ${a.provider} ${a.model} (${a.voice})` };
}

/** A readable message for a getUserMedia / AudioContext failure. */
export function microphoneErrorMessage(error: unknown, secure: boolean = true): string {
  const name = typeof error === "object" && error !== null && "name" in error ? String((error as { name: unknown }).name) : "";
  if (!secure || name === "InsecureContextError") return "Recording needs a secure page: open the console on http://localhost or https.";
  switch (name) {
    case "NotAllowedError":
    case "SecurityError":
      return "Microphone permission was denied. Allow the microphone for this page in the browser's site settings, then press Speak again — or type the retailer's words.";
    case "NotFoundError":
    case "OverconstrainedError":
      return "No microphone was found. Connect one and press Speak again — or type the retailer's words.";
    case "NotReadableError":
    case "AbortError":
      return "The microphone could not be opened (another application may be using it). Close it and press Speak again.";
    default:
      return error instanceof Error && error.message ? error.message : "The microphone could not be started.";
  }
}

/** A short title for an API error, so the message underneath reads in context. */
export function errorTitle(error: ErrorBody): string {
  const code = error.code;
  if (code.startsWith("STT_")) return "Speech recognition failed";
  if (code.startsWith("TTS_")) return "Speech output failed";
  if (code === "LLM_NOT_CONFIGURED") return "Live model not configured";
  if (code === "LIVE_MODE_DISABLED") return "Live mode is off";
  if (code === "MICROPHONE") return "Microphone unavailable";
  if (code === "VOICE_INPUT_UNAVAILABLE") return "Voice input is off for this call";
  if (/AUDIO|UNSUPPORTED_MEDIA_TYPE|CONTENT_MISMATCH/.test(code)) return "Recording not accepted";
  if (code === "UNSUPPORTED_SPEECH_LANGUAGE") return "Speech language not supported";
  if (code === "SCRIPT_MISMATCH") return "Not the next scripted line";
  if (code === "TURN_IN_PROGRESS") return "Still working on the previous turn";
  return "Request failed";
}

/** The one-line status shown next to the microphone button. */
export function phaseLabel(s: { recording: boolean; seconds: number; limit: number; busy: string | null; speaking: boolean; live: boolean; voiceTurn: boolean }): string {
  if (s.recording) return `Recording… ${s.seconds.toFixed(0)} s of ${s.limit} s — press Stop & send when you finish`;
  if (s.busy === "turn") {
    if (!s.voiceTurn) return s.live ? "Agent thinking (live model)…" : "Agent thinking (simulated)…";
    return s.live ? "Processing: speech recognition → agent → speech…" : "Processing (simulated providers)…";
  }
  if (s.busy === "start") return "Starting the call…";
  if (s.speaking) return "Agent speaking";
  return "Agent idle";
}

/** Seconds after which recording stops by itself: a margin under the server's per-utterance limit. */
export function autoStopSeconds(maxAudioSeconds: number | undefined): number {
  const limit = maxAudioSeconds ?? 30;
  return Math.max(1, Math.floor(limit - 5));
}
