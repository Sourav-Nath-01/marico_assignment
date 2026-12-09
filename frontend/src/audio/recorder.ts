// Microphone recorder: one utterance -> 16 kHz mono 16-bit WAV (the format the backend checks exactly).
// Turn-based: start, speak, stop. Recording stops by itself at MAX_SECONDS (Sarvam REST accepts 30 s).

import { downsample, encodeWav, merge, TARGET_RATE } from "./wav";

export const MAX_SECONDS = 25;

export class Recorder {
  private context: AudioContext | null = null;
  private stream: MediaStream | null = null;
  private node: ScriptProcessorNode | null = null;
  private chunks: Float32Array[] = [];
  private timer: number | undefined;

  constructor(private onAutoStop: () => void) {}

  get recording(): boolean {
    return this.context !== null;
  }

  async start(): Promise<void> {
    if (!navigator.mediaDevices?.getUserMedia) {
      throw new Error("This browser cannot record audio here (use Chrome or Firefox on http://localhost).");
    }
    this.stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    this.context = new AudioContext();
    const source = this.context.createMediaStreamSource(this.stream);
    this.node = this.context.createScriptProcessor(4096, 1, 1);
    this.chunks = [];
    this.node.onaudioprocess = (event) => {
      this.chunks.push(new Float32Array(event.inputBuffer.getChannelData(0)));
    };
    source.connect(this.node);
    this.node.connect(this.context.destination); // required for onaudioprocess in some browsers; output is silent
    this.timer = window.setTimeout(() => this.onAutoStop(), MAX_SECONDS * 1000);
  }

  /** Stop and return the utterance as a WAV blob (in memory only; nothing is stored). */
  async stop(): Promise<{ wav: Blob; seconds: number }> {
    window.clearTimeout(this.timer);
    const rate = this.context?.sampleRate ?? TARGET_RATE;
    this.node?.disconnect();
    this.stream?.getTracks().forEach((t) => t.stop());
    await this.context?.close();
    this.context = null;
    this.node = null;
    this.stream = null;
    const samples = downsample(merge(this.chunks), rate, TARGET_RATE);
    this.chunks = [];
    const bytes = encodeWav(samples, TARGET_RATE);
    return { wav: new Blob([bytes], { type: "audio/wav" }), seconds: samples.length / TARGET_RATE };
  }

  cancel(): void {
    window.clearTimeout(this.timer);
    this.node?.disconnect();
    this.stream?.getTracks().forEach((t) => t.stop());
    void this.context?.close();
    this.context = null;
    this.chunks = [];
  }
}
