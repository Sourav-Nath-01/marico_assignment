import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiFailure, type AgentAudio, type CallState, type DemoScenario, type ErrorBody, type Health, type Mode, type Retailer, type TurnResponse } from "./api";
import { Recorder } from "./audio/recorder";
import { CallPanel } from "./components/CallPanel";
import { ExceptionsPanel } from "./components/ExceptionsPanel";
import { IntelligencePanel } from "./components/IntelligencePanel";
import { OrderPanel } from "./components/OrderPanel";
import { RetailerPanel } from "./components/RetailerPanel";
import { Transcript } from "./components/Transcript";
import { Badge } from "./components/ui";
import { autoStopSeconds, liveReadiness, microphoneErrorMessage } from "./status";

const asError = (e: unknown): ErrorBody =>
  e instanceof ApiFailure
    ? e.body
    : { code: "ERROR", message: e instanceof Error ? e.message : String(e), retryable: false, text_fallback: true, details: {} };

export default function App() {
  const [health, setHealth] = useState<Health | null>(null);
  const [retailers, setRetailers] = useState<Retailer[]>([]);
  const [featured, setFeatured] = useState<DemoScenario[]>([]);
  const [more, setMore] = useState<DemoScenario[]>([]);
  const [retailer, setRetailer] = useState<Retailer | null>(null);
  const [scenario, setScenario] = useState<DemoScenario | null>(null);
  const [mode, setMode] = useState<Mode>("SIMULATED");
  const [voiceOutput, setVoiceOutput] = useState(true);
  const [call, setCall] = useState<CallState | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<ErrorBody | null>(null);
  const [notices, setNotices] = useState<string[]>([]);
  const [recording, setRecording] = useState(false);
  const [recordSeconds, setRecordSeconds] = useState(0);
  const [speaking, setSpeaking] = useState(false);
  const [sttLanguage, setSttLanguage] = useState("Hindi");
  const [lastAudio, setLastAudio] = useState<AgentAudio | null>(null); // the newest reply, for the replay control
  const [voiceTurn, setVoiceTurn] = useState(false); // the turn in flight was recorded (vs typed)
  const audio = useRef<HTMLAudioElement | null>(null);
  const recorder = useRef<Recorder | null>(null);
  const tick = useRef<number | undefined>(undefined);
  const stopAndSendRef = useRef<() => void>(() => undefined);

  useEffect(() => {
    Promise.all([api.health(), api.retailers(), api.scenarios()])
      .then(([h, r, s]) => {
        setHealth(h);
        setRetailers(r.retailers);
        setFeatured(s.featured);
        setMore(s.more);
        setRetailer(r.retailers.find((x) => x.retailer_id === "R039") ?? r.retailers[0] ?? null);
      })
      .catch((e) => setError(asError(e)));
  }, []);

  const stopPlayback = useCallback(() => {
    audio.current?.pause();
    audio.current = null;
    setSpeaking(false);
  }, []);

  const play = useCallback(
    (clip: AgentAudio | null) => {
      stopPlayback();
      if (!clip) return;
      setLastAudio(clip);
      const element = new Audio(`data:${clip.media_type};base64,${clip.base64}`);
      audio.current = element;
      element.onplaying = () => setSpeaking(true);
      element.onended = () => setSpeaking(false);
      element.onpause = () => setSpeaking(false);
      element.play().catch(() => setSpeaking(false));
    },
    [stopPlayback],
  );

  const applyTurn = (turn: TurnResponse) => {
    setCall(turn.state);
    setNotices(turn.notices.concat(turn.audio_error ? [`Voice output unavailable: ${turn.audio_error.message}`] : []));
    play(turn.audio);
  };

  const refresh = async (callId: string) => {
    try {
      setCall(await api.state(callId));
    } catch {
      /* keep the last known state */
    }
  };

  const selectScenario = (s: DemoScenario) => {
    setScenario(s);
    setMode("SIMULATED");
    const r = retailers.find((x) => x.retailer_id === s.retailer_id);
    if (r) setRetailer(r);
    setSttLanguage(s.scenario_id === "D02" ? "English" : "Hindi");
  };

  const selectRetailer = (r: Retailer) => {
    setRetailer(r);
    if (scenario && scenario.retailer_id !== r.retailer_id) setScenario(null);
    setSttLanguage(["Hindi", "English", "Hinglish"].includes(r.preferred_language) ? r.preferred_language : "English");
  };

  const start = async () => {
    if (!retailer) return;
    setBusy("start");
    setError(null);
    setNotices([]);
    stopPlayback();
    setLastAudio(null);
    try {
      const s = await api.start(retailer.retailer_id, mode, mode === "SIMULATED" ? scenario?.scenario_id ?? null : null, voiceOutput);
      setCall(s.state);
      setNotices(s.notices.concat(s.audio_error ? [`Voice output unavailable: ${s.audio_error.message}`] : []));
      play(s.audio);
      if (s.blocked) api.retailers().then((r) => setRetailers(r.retailers)).catch(() => undefined);
    } catch (e) {
      setError(asError(e));
    } finally {
      setBusy(null);
    }
  };

  const end = async () => {
    if (!call) return;
    if (recorder.current?.recording) recorder.current.cancel();
    setRecording(false);
    stopPlayback();
    setBusy("end");
    try {
      setCall(await api.end(call.call_id));
    } catch (e) {
      setError(asError(e));
    } finally {
      setBusy(null);
    }
  };

  const sendText = async (text: string) => {
    if (!call) return;
    stopPlayback();
    setVoiceTurn(false);
    setBusy("turn");
    setError(null);
    try {
      applyTurn(await api.text(call.call_id, text));
    } catch (e) {
      setError(asError(e));
      await refresh(call.call_id);
    } finally {
      setBusy(null);
    }
  };

  const stopAndSend = async () => {
    const rec = recorder.current;
    if (!rec?.recording || !call) return;
    window.clearInterval(tick.current);
    setRecording(false);
    setVoiceTurn(true);
    setBusy("turn");
    setError(null);
    try {
      const { wav } = await rec.stop();
      applyTurn(await api.audio(call.call_id, wav, sttLanguage));
    } catch (e) {
      setError(asError(e)); // the call is intact: the retailer can continue by text
      await refresh(call.call_id);
    } finally {
      setBusy(null);
    }
  };
  stopAndSendRef.current = () => void stopAndSend();

  const mic = async () => {
    if (recorder.current?.recording) {
      await stopAndSend();
      return;
    }
    stopPlayback(); // barge-in: stop the agent and record a new utterance
    setError(null);
    const rec = new Recorder(() => stopAndSendRef.current(), recordLimit);
    recorder.current = rec;
    try {
      await rec.start();
      setRecording(true);
      setRecordSeconds(0);
      const began = Date.now();
      tick.current = window.setInterval(() => setRecordSeconds((Date.now() - began) / 1000), 250);
    } catch (e) {
      setError({ code: "MICROPHONE", message: microphoneErrorMessage(e, window.isSecureContext !== false), retryable: true, text_fallback: true, details: {} });
    }
  };

  const live = mode === "LIVE";
  const readiness = liveReadiness(health);
  const recordLimit = autoStopSeconds(health?.voice_limits?.max_audio_seconds);
  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <span className="logo" aria-hidden>
            GT
          </span>
          <div>
            <h1>General Trade Telecalling Agent</h1>
            <p>Demonstration console · turn-based voice and text · AI assistant (disclosed)</p>
          </div>
        </div>
        <div className="topbar-status">
          <Badge tone={live ? "live" : "sim"}>{live ? "LIVE providers (paid)" : "SIMULATED providers"}</Badge>
          {health && !readiness.offered && (
            <Badge tone="neutral" title="LIVE needs MARICO_LIVE_MODE=1 and credentials">
              Live mode off
            </Badge>
          )}
          {readiness.offered && (
            <>
              <Badge tone={readiness.canStart ? "live" : "warn"} title={health?.modes.LIVE.providers?.llm.model}>
                Live LLM {readiness.canStart ? "ready" : "not configured"}
              </Badge>
              <Badge tone={readiness.voiceIn ? "live" : "warn"} title="Sarvam speech-to-text and text-to-speech">
                Live voice {readiness.voiceIn ? "ready" : "off (no SARVAM_API_KEY)"}
              </Badge>
            </>
          )}
          <Badge tone="neutral">Snapshot 2026-11-20</Badge>
        </div>
      </header>
      <main className="grid">
        <aside className="col left">
          <RetailerPanel
            retailers={retailers}
            selected={retailer}
            onSelect={selectRetailer}
            featured={featured}
            more={more}
            scenarioId={scenario?.scenario_id ?? null}
            onScenario={selectScenario}
            disabled={call?.status === "IN_PROGRESS"}
          />
        </aside>
        <section className="col middle">
          <CallPanel
            health={health}
            mode={mode}
            onMode={(m) => setMode(m)}
            voiceOutput={voiceOutput}
            onVoiceOutput={setVoiceOutput}
            retailer={retailer}
            scenario={scenario}
            call={call}
            busy={busy}
            recording={recording}
            recordSeconds={recordSeconds}
            speaking={speaking}
            readiness={readiness}
            recordLimit={recordLimit}
            voiceTurn={voiceTurn}
            lastAudio={lastAudio}
            onReplay={() => play(lastAudio)}
            sttLanguage={sttLanguage}
            onSttLanguage={setSttLanguage}
            error={error}
            notices={notices}
            onStart={start}
            onEnd={end}
            onMic={mic}
            onStopPlayback={stopPlayback}
            onSendText={sendText}
            onDismissError={() => setError(null)}
          />
          <Transcript call={call} />
        </section>
        <aside className="col right">
          <OrderPanel call={call} />
          <IntelligencePanel call={call} />
          <ExceptionsPanel call={call} />
        </aside>
      </main>
    </div>
  );
}
