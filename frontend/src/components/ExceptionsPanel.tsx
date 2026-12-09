import type { CallState, RecordRow } from "../api";
import { Badge, Card, Empty, humanise } from "./ui";

function Rows(props: { title: string; rows: RecordRow[]; fields: [string, string][]; tone: "warn" | "bad" | "info" }) {
  if (props.rows.length === 0) return null;
  return (
    <div className="exc-group">
      <h3>
        {props.title} <Badge tone={props.tone}>{props.rows.length}</Badge>
      </h3>
      {props.rows.map((row, i) => (
        <dl key={i} className="facts compact">
          {props.fields.map(([key, label]) =>
            row[key] !== null && row[key] !== undefined && row[key] !== "" ? (
              <div key={key} className="fact-pair">
                <dt>{label}</dt>
                <dd>{typeof row[key] === "string" && /^[A-Z_]+$/.test(String(row[key])) ? humanise(String(row[key])) : String(row[key])}</dd>
              </div>
            ) : null,
          )}
        </dl>
      ))}
    </div>
  );
}

export function ExceptionsPanel(props: { call: CallState | null }) {
  const x = props.call?.exceptions;
  const count = x
    ? (x.do_not_call_block ? 1 : 0) + x.do_not_call_requests.length + x.callbacks.length + x.complaints.length + x.escalations.length + x.market_insights.length
    : 0;
  return (
    <Card title="Exceptions" tag="F" className="exc-card">
      {(!x || count === 0) && <Empty>No callback, complaint, escalation or do-not-call event in this call.</Empty>}
      {x?.do_not_call_block && (
        <div className="exc-group">
          <h3>
            Do-not-call block <Badge tone="bad">blocked</Badge>
          </h3>
          <p className="small">
            Blocked before the conversation: {x.do_not_call_block.reasons.join(", ")}. No speech recognition, model or
            speech synthesis request was made.
          </p>
        </div>
      )}
      {x && (
        <>
          <Rows title="Do-not-call request" tone="bad" rows={x.do_not_call_requests} fields={[["source", "Source"], ["created_at", "Recorded"]]} />
          <Rows
            title="Callback requests"
            tone="warn"
            rows={x.callbacks}
            fields={[["reason", "Reason"], ["requested_time_text", "Retailer's words"], ["interpreted_earliest_local", "Earliest (interpreted)"], ["interpretation_note", "Note"], ["status", "Status"]]}
          />
          <Rows title="Complaints" tone="bad" rows={x.complaints} fields={[["category", "Category"], ["summary", "Summary"], ["status", "Status"]]} />
          <Rows title="Human escalations" tone="warn" rows={x.escalations} fields={[["reason", "Reason"], ["priority", "Priority"], ["summary", "Summary"], ["status", "Status"]]} />
          <Rows title="Market insights" tone="info" rows={x.market_insights} fields={[["insight_type", "Type"], ["summary", "Summary"]]} />
        </>
      )}
    </Card>
  );
}
