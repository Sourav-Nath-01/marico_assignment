import type { ReactNode } from "react";

export function Card(props: { title: string; tag?: string; actions?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <section className={`card ${props.className ?? ""}`}>
      <header className="card-head">
        <h2>
          {props.tag && <span className="card-tag">{props.tag}</span>}
          {props.title}
        </h2>
        {props.actions}
      </header>
      <div className="card-body">{props.children}</div>
    </section>
  );
}

export type Tone = "neutral" | "good" | "warn" | "bad" | "info" | "sim" | "live";

export function Badge(props: { tone?: Tone; children: ReactNode; title?: string }) {
  return (
    <span className={`badge badge-${props.tone ?? "neutral"}`} title={props.title}>
      {props.children}
    </span>
  );
}

export function Empty(props: { children: ReactNode }) {
  return <p className="empty">{props.children}</p>;
}

const inr = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR", maximumFractionDigits: 0 });
export const formatINR = (value: number) => inr.format(value);

export function codeTone(code: string, ok?: boolean): Tone {
  if (ok === false) return "bad";
  if (/CONFIRMED|RESOLVED|ADDED|UPDATED|READY|^OK$|GRANTED|AVAILABLE/.test(code)) return "good";
  if (/UNCLEAR|AMBIGU|CLARIF|LOW_|REQUIRED|PARTIAL|SHORT/.test(code)) return "warn";
  if (/INSUFFICIENT|OUT_OF|REFUS|DECLIN|BLOCK|ERROR|NOT_/.test(code)) return "bad";
  return "neutral";
}

export const humanise = (value: string | null | undefined) =>
  value ? value.toLowerCase().replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase()) : "—";
