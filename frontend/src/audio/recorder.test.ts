import { afterEach, describe, expect, it, vi } from "vitest";
import { microphoneErrorMessage } from "../status";
import { MAX_SECONDS, Recorder } from "./recorder";

// A stand-in for the browser's microphone: getUserMedia, an AudioContext and a ScriptProcessorNode.
// The Recorder under test is the real one; only the browser APIs are replaced.
function installMicrophone(options: { sampleRate?: number; refuse?: unknown; contextFails?: boolean; secure?: boolean } = {}) {
  const track = { stopped: false, stop() { this.stopped = true; } };
  const stream = { getTracks: () => [track] };
  let processor: { onaudioprocess: ((e: unknown) => void) | null; connect: () => void; disconnect: () => void } | null = null;
  const contexts: { closed: boolean }[] = [];
  class FakeAudioContext {
    sampleRate = options.sampleRate ?? 48000;
    destination = {};
    closed = false;
    constructor() {
      if (options.contextFails) throw new Error("audio device busy");
      contexts.push(this);
    }
    createMediaStreamSource() {
      return { connect: () => undefined };
    }
    createScriptProcessor() {
      processor = { onaudioprocess: null, connect: () => undefined, disconnect: () => undefined };
      return processor;
    }
    async close() {
      this.closed = true;
    }
  }
  const getUserMedia = options.refuse ? vi.fn().mockRejectedValue(options.refuse) : vi.fn().mockResolvedValue(stream);
  vi.stubGlobal("window", { setTimeout, clearTimeout, isSecureContext: options.secure ?? true });
  vi.stubGlobal("navigator", { mediaDevices: { getUserMedia } });
  vi.stubGlobal("AudioContext", FakeAudioContext);
  return {
    track,
    contexts,
    getUserMedia,
    speak(seconds: number, rate = options.sampleRate ?? 48000) {
      const samples = new Float32Array(Math.round(seconds * rate)).map((_, i) => 0.3 * Math.sin((2 * Math.PI * 220 * i) / rate));
      processor?.onaudioprocess?.({ inputBuffer: { getChannelData: () => samples } });
    },
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("Recorder", () => {
  it("asks for one mono channel with echo cancellation and noise suppression", async () => {
    const mic = installMicrophone();
    await new Recorder(() => undefined).start();
    expect(mic.getUserMedia).toHaveBeenCalledWith({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
  });

  it("turns the captured microphone audio into a 16 kHz mono WAV and releases the microphone", async () => {
    const mic = installMicrophone({ sampleRate: 48000 });
    const recorder = new Recorder(() => undefined);
    await recorder.start();
    expect(recorder.recording).toBe(true);
    mic.speak(1.0);
    const { wav, seconds } = await recorder.stop();
    expect(wav.type).toBe("audio/wav");
    expect(seconds).toBe(1);
    const bytes = new Uint8Array(await wav.arrayBuffer());
    const view = new DataView(bytes.buffer);
    expect(String.fromCharCode(...bytes.slice(0, 4))).toBe("RIFF");
    expect(view.getUint32(24, true)).toBe(16000); // resampled from 48 kHz
    expect(view.getUint32(40, true)).toBe(16000 * 2); // 1 s of 16-bit samples
    expect(bytes.slice(44).some((b) => b !== 0)).toBe(true); // the captured sound, not silence
    expect(mic.track.stopped).toBe(true);
    expect(mic.contexts[0].closed).toBe(true);
    expect(recorder.recording).toBe(false);
  });

  it("stops by itself at the configured limit", async () => {
    vi.useFakeTimers();
    installMicrophone();
    const onAutoStop = vi.fn();
    await new Recorder(onAutoStop, 3).start();
    vi.advanceTimersByTime(2999);
    expect(onAutoStop).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    expect(onAutoStop).toHaveBeenCalledOnce();
  });

  it("defaults to a limit under the 30-second provider ceiling", () => {
    expect(MAX_SECONDS).toBeLessThan(30);
  });

  it("reports a refused microphone permission in plain words", async () => {
    installMicrophone({ refuse: Object.assign(new Error("Permission denied"), { name: "NotAllowedError" }) });
    const error = await new Recorder(() => undefined).start().catch((e) => e);
    expect(microphoneErrorMessage(error)).toMatch(/permission was denied/i);
  });

  it("refuses to record on an insecure page", async () => {
    const mic = installMicrophone({ secure: false });
    const error = await new Recorder(() => undefined).start().catch((e) => e);
    expect(error.name).toBe("InsecureContextError");
    expect(microphoneErrorMessage(error)).toMatch(/secure page/);
    expect(mic.getUserMedia).not.toHaveBeenCalled();
  });

  it("releases the microphone when the audio graph cannot be built", async () => {
    const mic = installMicrophone({ contextFails: true });
    const recorder = new Recorder(() => undefined);
    await expect(recorder.start()).rejects.toThrow("audio device busy");
    expect(mic.track.stopped).toBe(true);
    expect(recorder.recording).toBe(false);
  });

  it("cancel discards the recording and releases the microphone", async () => {
    const mic = installMicrophone();
    const recorder = new Recorder(() => undefined);
    await recorder.start();
    mic.speak(0.5);
    recorder.cancel();
    expect(mic.track.stopped).toBe(true);
    expect(recorder.recording).toBe(false);
  });
});
