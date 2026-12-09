import { useEffect, useRef } from "react";
import type { CallState } from "../api";
import { Badge, Card, Empty } from "./ui";

export function Transcript(props: { call: CallState | null }) {
  const end = useRef<HTMLDivElement>(null);
  const entries = props.call?.transcript ?? [];
  useEffect(() => end.current?.scrollIntoView({ block: "end" }), [entries.length]);

  return (
    <Card title="Conversation" tag="C" className="transcript-card">
      {entries.length === 0 && <Empty>The conversation appears here once a call starts.</Empty>}
      <div className="transcript">
        {entries.map((e, i) => (
          <div key={i} className={`msg ${e.speaker}`}>
            <div className="msg-head">
              <span>{e.speaker === "agent" ? "Agent (AI)" : "Retailer"}</span>
              {e.speaker === "retailer" && (
                <Badge tone={e.channel === "voice" ? "info" : "neutral"}>{e.channel === "voice" ? "voice" : "text"}</Badge>
              )}
              {e.speaker === "retailer" && e.transcription && (
                <Badge tone={e.transcription.simulated ? "sim" : "live"} title={e.transcription.confidence_basis}>
                  STT {e.transcription.simulated ? "simulated" : e.transcription.provider}
                  {e.transcription.confidence !== null ? ` · conf ${e.transcription.confidence.toFixed(2)}` : ""}
                </Badge>
              )}
              {e.speaker === "retailer" && e.transcription?.low_confidence && <Badge tone="warn">low confidence</Badge>}
              {e.speaker === "agent" && e.audio && (
                <Badge tone={e.audio.simulated ? "sim" : "live"}>
                  {e.audio.simulated ? "simulated audio (chime)" : `voice · ${e.audio.provider} ${e.audio.voice}`}
                </Badge>
              )}
              {e.speaker === "agent" && e.audio_error && <Badge tone="warn" title={e.audio_error.message}>text only</Badge>}
              {e.status && e.status !== "OK" && <Badge tone="warn">{e.status.replace(/_/g, " ").toLowerCase()}</Badge>}
              {e.latency && <span className="latency">{e.latency.total_ms} ms</span>}
            </div>
            <div className="msg-text">{e.text === "" ? <em>(silence)</em> : e.text}</div>
            {e.notices && e.notices.length > 0 && <div className="msg-note">{e.notices.join(" ")}</div>}
          </div>
        ))}
        <div ref={end} />
      </div>
    </Card>
  );
}
