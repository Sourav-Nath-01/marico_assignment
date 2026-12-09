import { describe, expect, it } from "vitest";
import { downsample, durationSeconds, encodeWav, merge, TARGET_RATE } from "./wav";

describe("wav encoding", () => {
  it("writes a 16-bit mono PCM WAV header", () => {
    const bytes = encodeWav(new Float32Array([0, 0.5, -0.5, 1, -1]), TARGET_RATE);
    const view = new DataView(bytes.buffer);
    const tag = (o: number) => String.fromCharCode(...bytes.slice(o, o + 4));
    expect(tag(0)).toBe("RIFF");
    expect(tag(8)).toBe("WAVE");
    expect(tag(36)).toBe("data");
    expect(view.getUint16(20, true)).toBe(1); // PCM
    expect(view.getUint16(22, true)).toBe(1); // mono
    expect(view.getUint32(24, true)).toBe(16000);
    expect(view.getUint16(34, true)).toBe(16);
    expect(view.getUint32(40, true)).toBe(10);
    expect(bytes.length).toBe(54);
  });

  it("clips samples outside [-1, 1]", () => {
    const view = new DataView(encodeWav(new Float32Array([2, -2]), 16000).buffer);
    expect(view.getInt16(44, true)).toBe(32767);
    expect(view.getInt16(46, true)).toBe(-32768);
  });
});

describe("downsampling", () => {
  it("reduces 48 kHz to 16 kHz by averaging", () => {
    const out = downsample(new Float32Array([0.3, 0.3, 0.3, 0.6, 0.6, 0.6]), 48000, 16000);
    expect(Array.from(out).map((v) => Number(v.toFixed(3)))).toEqual([0.3, 0.6]);
  });

  it("leaves audio at or below the target rate unchanged", () => {
    const input = new Float32Array([0.1, 0.2]);
    expect(downsample(input, 16000, 16000)).toBe(input);
  });

  it("merges chunks in order and reports duration", () => {
    const merged = merge([new Float32Array([1, 2]), new Float32Array([3])]);
    expect(Array.from(merged)).toEqual([1, 2, 3]);
    expect(durationSeconds(32000, 16000)).toBe(2);
  });
});
