import { useEffect, useState } from "react";
import type { AgentAudio, CallState, DemoScenario, ErrorBody, Health, Mode, Retailer } from "../api";
import { errorTitle, phaseLabel, providerBadge, type LiveReadiness } from "../status";
import { Badge, Card, humanise } from "./ui";

interface Props {
  health: Health | null;
  mode: Mode;
  onMode: (mode: Mode) => void;
  voiceOutput: boolean;
  onVoiceOutput: (on: boolean) => void;
  retailer: Retailer | null;
  scenario: DemoScenario | null;
  call: CallState | null;
  busy: string | null;
  recording: boolean;
  recordSeconds: number;
  speaking: boolean;
  readiness: LiveReadiness;
  recordLimit: number;
  voiceTurn: boolean;
  lastAudio: AgentAudio | null;
  onReplay: () => void;
  sttLanguage: string;
  onSttLanguage: (language: string) => void;
  error: ErrorBody | null;
  notices: string[];
  onStart: () => void;
  onEnd: () => void;
  onMic: () => void;
  onStopPlayback: () => void;
  onSendText: (text: string) => void;
  onDismissError: () => void;
}

const STT_LANGUAGES = ["Hindi", "English", "Hinglish", "Auto"];

export function CallPanel(p: Props) {
  const live = p.mode === "LIVE";
  const liveAvailable = p.readiness.offered;
  const inCall = p.call?.status === "IN_PROGRESS";
  const [draft, setDraft] = useState("");
  const nextLine = p.call?.script?.next_line ?? null;
  useEffect(() => setDraft(""), [p.call?.call_id]);

  const stt = p.call?.providers.find((x) => x.role === "stt");
  const voiceInput = inCall && stt !== undefined && stt.provider !== null;
  const canStart =
    !inCall && p.retailer !== null && !p.busy && (live ? p.readiness.canStart : p.scenario !== null || p.retailer.do_not_call);

  return (
    <Card
      title="Call"
      tag="B"
      className="call-card"
      actions={
        <div className="mode-switch" role="radiogroup" aria-label="Provider mode">
          <button
            role="radio"
            aria-checked={!live}
            className={!live ? "on" : ""}
            disabled={inCall}
            onClick={() => p.onMode("SIMULATED")}
          >
            Simulated
          </button>
          <button
            role="radio"
            aria-checked={live}
            className={live ? "on" : ""}
            disabled={inCall || !liveAvailable}
            title={liveAvailable ? "Real Anthropic and Sarvam requests (paid)" : p.readiness.problems.join(" ")}
            onClick={() => p.onMode("LIVE")}
          >
            Live
          </button>
        </div>
      }
    >
      <p className="voice-note">
        Turn-based voice: record one utterance, the agent answers, then speak again. This is a browser demonstration, not
        real-time telephony.
      </p>

      <div className="call-setup">
        <div>
          <span className="label">Retailer</span>
          <strong>{p.retailer ? `${p.retailer.retailer_name} (${p.retailer.retailer_id})` : "Select a retailer"}</strong>
        </div>
        <div>
          <span className="label">{live ? "Conversation" : "Demo script"}</span>
          <strong>
            {live ? "Unscripted (live model)" : p.scenario ? `${p.scenario.scenario_id} — ${p.scenario.title}` : p.retailer?.do_not_call ? "Do-not-call check only" : "Choose a demo call"}
          </strong>
        </div>
        <label className="toggle">
          <input type="checkbox" checked={p.voiceOutput} disabled={inCall} onChange={(e) => p.onVoiceOutput(e.target.checked)} />
          Speak replies
        </label>
      </div>

      {live && !inCall && p.readiness.problems.length > 0 && (
        <ul className="notices readiness" aria-label="Live provider configuration">
          {p.readiness.problems.map((problem) => (
            <li key={problem}>{problem}</li>
          ))}
        </ul>
      )}

      <div className="call-actions">
        {!inCall ? (
          <button className="primary" disabled={!canStart} onClick={p.onStart}>
            {p.busy === "start" ? "Starting…" : "Start simulated call".replace("simulated", live ? "live" : "simulated")}
          </button>
        ) : (
          <button className="danger" disabled={p.busy !== null && p.busy !== "turn"} onClick={p.onEnd}>
            End call
          </button>
        )}
        <button
          className={`mic ${p.recording ? "recording" : ""}`}
          disabled={!voiceInput || (p.busy !== null && !p.recording)}
          onClick={p.onMic}
          aria-pressed={p.recording}
          title={voiceInput ? "Click to start speaking; click again to send" : stt?.detail ?? "Start a call first"}
        >
          <span className="mic-dot" />
          {p.recording ? `Stop & send (${p.recordSeconds.toFixed(0)} s)` : live ? "Speak" : "Speak (simulated STT)"}
        </button>
        <select value={p.sttLanguage} onChange={(e) => p.onSttLanguage(e.target.value)} aria-label="Speech language" disabled={p.recording}>
          {STT_LANGUAGES.map((l) => (
            <option key={l} value={l}>
              {l === "Auto" ? "Auto (Hindi/English)" : l}
            </option>
          ))}
        </select>
        <div className={`speaking ${p.speaking ? "on" : ""}`} aria-live="polite" data-busy={p.busy ?? ""} data-recording={p.recording ? "1" : ""}>
          <span className="bars">
            <i />
            <i />
            <i />
          </span>
          {phaseLabel({ recording: p.recording, seconds: p.recordSeconds, limit: p.recordLimit, busy: p.busy, speaking: p.speaking, live, voiceTurn: p.voiceTurn })}
          {p.speaking && (
            <button className="link" onClick={p.onStopPlayback}>
              Stop
            </button>
          )}
          {!p.speaking && !p.recording && p.busy === null && p.lastAudio && (
            <button className="link" onClick={p.onReplay} title={p.lastAudio.simulated ? "A chime stands in for speech in simulated mode" : "Play the agent's last spoken reply again"}>
              {p.lastAudio.simulated ? "Replay chime" : "Replay reply"}
            </button>
          )}
        </div>
      </div>

      {p.call && (
        <div className="providers">
          {p.call.providers.map((x) => {
            const b = providerBadge(x);
            return (
              <Badge key={x.role} tone={b.tone} title={b.title}>
                {b.text}
              </Badge>
            );
          })}
          {p.call.conversation.state && <Badge tone="info">State: {humanise(p.call.conversation.state)}</Badge>}
          {p.call.conversation.language && <Badge tone="info">Language: {p.call.conversation.language}</Badge>}
        </div>
      )}

      {p.error && (
        <div className="alert" role="alert">
          <strong>{errorTitle(p.error)}:</strong> {p.error.message} <span className="muted">({p.error.code})</span>
          {p.error.text_fallback && <span className="hint"> The call is unchanged — continue by text below.</span>}
          {typeof p.error.details?.expected === "string" && (
            <span className="hint"> Next scripted line: “{p.error.details.expected as string}”</span>
          )}
          <button className="link" onClick={p.onDismissError}>
            Dismiss
          </button>
        </div>
      )}
      {p.notices.length > 0 && (
        <ul className="notices">
          {p.notices.map((n) => (
            <li key={n}>{n}</li>
          ))}
        </ul>
      )}

      {inCall && !live && p.call?.script && (
        <div className="script-box">
          <div className="label">
            Next scripted retailer line ({p.call.script.position + 1} of {p.call.script.total})
            {p.call.script.next_confidence !== null && (
              <Badge tone="warn">simulated transcript confidence {p.call.script.next_confidence}</Badge>
            )}
          </div>
          <p className="script-line">{nextLine === "" ? "(silence — the retailer says nothing)" : nextLine ?? "End of script"}</p>
          <div className="script-actions">
            <button disabled={nextLine === null || p.busy !== null} onClick={() => nextLine !== null && p.onSendText(nextLine)}>
              Send as text
            </button>
            <span className="muted">or press Speak: simulated speech recognition returns this line.</span>
          </div>
        </div>
      )}

      {inCall && live && (
        <form
          className="text-input"
          onSubmit={(e) => {
            e.preventDefault();
            if (draft.trim() && !p.busy) {
              p.onSendText(draft);
              setDraft("");
            }
          }}
        >
          <input
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            placeholder="Type the retailer's words (text fallback)"
            aria-label="Retailer text"
            maxLength={2000}
          />
          <button type="submit" disabled={!draft.trim() || p.busy !== null}>
            Send
          </button>
        </form>
      )}

      {p.call && p.call.status !== "IN_PROGRESS" && (
        <div className={`call-result ${p.call.status === "BLOCKED" ? "blocked" : ""}`}>
          {p.call.status === "BLOCKED"
            ? `Blocked before any speech or model request: ${p.call.exceptions.do_not_call_block?.reasons.join(", ")}`
            : `Call ended — outcome ${humanise(p.call.conversation.outcome)}`}
        </div>
      )}
    </Card>
  );
}
