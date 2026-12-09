import { useState } from "react";
import type { CallState } from "../api";
import { Badge, Card, codeTone, Empty, formatINR, humanise } from "./ui";

const TABS = ["Context", "Recs", "SKU & stock", "Tools"] as const;
type Tab = (typeof TABS)[number];

export function IntelligencePanel(props: { call: CallState | null }) {
  const [tab, setTab] = useState<Tab>("SKU & stock");
  const intel = props.call?.intelligence;
  return (
    <Card
      title="Intelligence"
      tag="D"
      className="intel-card"
      actions={
        <div className="tabs" role="tablist">
          {TABS.map((t) => (
            <button key={t} role="tab" aria-selected={tab === t} className={tab === t ? "on" : ""} onClick={() => setTab(t)}>
              {t}
            </button>
          ))}
        </div>
      }
    >
      {!intel && <Empty>Tool results appear here as the agent works.</Empty>}
      {intel && tab === "Context" && (
        intel.retailer_context ? (
          <>
            <dl className="facts compact">
              <dt>Outlet</dt>
              <dd>
                {intel.retailer_context.retailer.name}, {intel.retailer_context.retailer.city} ·{" "}
                {intel.retailer_context.retailer.outlet_type} · {intel.retailer_context.retailer.segment}
              </dd>
              <dt>Brands</dt>
              <dd>{intel.retailer_context.preferred_brands.join(", ")}</dd>
              <dt>Cycle</dt>
              <dd>every {intel.retailer_context.purchase_frequency_days} days</dd>
              <dt>Typical order</dt>
              <dd>{formatINR(intel.retailer_context.typical_order_value_inr)}</dd>
            </dl>
            <table className="mini">
              <thead>
                <tr>
                  <th>Recent purchases</th>
                  <th className="num">Last qty</th>
                  <th className="num">Days ago</th>
                </tr>
              </thead>
              <tbody>
                {intel.retailer_context.purchase_history.map((h) => (
                  <tr key={h.sku_id}>
                    <td>{h.product}</td>
                    <td className="num">{h.last_order_quantity_units}</td>
                    <td className="num">{h.days_since_last_order}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </>
        ) : (
          <Empty>Not looked up in this call. Context is used only after identity and permission.</Empty>
        )
      )}
      {intel && tab === "Recs" && (
        intel.recommendations ? (
          <>
            <p className="muted small">{intel.recommendations.message}</p>
            <ul className="recs">
              {intel.recommendations.suggestions.map((s) => (
                <li key={s.sku_id} title={s.reason}>
                  <span className="rank">{s.rank}</span>
                  <span>
                    {s.product} <span className="sku">{s.sku_id}</span>
                  </span>
                  <span className="num">{s.suggested_quantity_units} units</span>
                  <Badge tone={s.stock_band === "Available" ? "good" : "warn"}>{s.stock_band}</Badge>
                </li>
              ))}
            </ul>
          </>
        ) : (
          <Empty>No recommendations requested in this call.</Empty>
        )
      )}
      {intel && tab === "SKU & stock" && (
        <>
          {intel.sku_resolution.length + intel.inventory_checks.length + intel.quantity_checks.length === 0 && (
            <Empty>No product, quantity or stock check yet.</Empty>
          )}
          {intel.sku_resolution.map((s, i) => (
            <div key={`s${i}`} className="check">
              <div>
                <span className="turn">T{s.turn}</span> SKU “{s.text}” <Badge tone={codeTone(s.code)}>{humanise(s.code)}</Badge>
                {s.matched_sku_id && <span className="sku">{s.matched_sku_id}</span>}
              </div>
              {s.candidates.length > 1 && (
                <div className="muted small">Candidates: {s.candidates.map((c) => `${c.product} (${c.sku_id})`).join(" · ")}</div>
              )}
              {s.clarify && <div className="muted small">Ask: {s.clarify}</div>}
            </div>
          ))}
          {intel.quantity_checks.map((q, i) => (
            <div key={`q${i}`} className="check">
              <span className="turn">T{q.turn}</span> Quantity “{String(q.arguments.quantity_text ?? "")}”{" "}
              <Badge tone={codeTone(q.code)}>{humanise(q.code)}</Badge>
              {q.message && <div className="muted small">{q.message}</div>}
            </div>
          ))}
          {intel.inventory_checks.map((c, i) => (
            <div key={`i${i}`} className="check">
              <span className="turn">T{c.turn}</span> Stock {c.product ?? c.sku_id}: requested {c.requested_units ?? "—"}, available{" "}
              {c.available_to_reserve_units ?? "—"} <Badge tone={codeTone(c.outcome ?? c.code)}>{humanise(c.outcome ?? c.code)}</Badge>
            </div>
          ))}
          {intel.alternatives.map((a, i) => (
            <div key={`a${i}`} className="check">
              <span className="turn">T{a.turn}</span> Alternatives for {a.sku_id}: {a.alternatives.map((x) => x.product).join(", ") || "none"}
            </div>
          ))}
        </>
      )}
      {intel && tab === "Tools" && (
        intel.tool_calls.length ? (
          <table className="mini">
            <thead>
              <tr>
                <th>Turn</th>
                <th>Tool</th>
                <th>Result</th>
                <th className="num">ms</th>
              </tr>
            </thead>
            <tbody>
              {intel.tool_calls.map((t, i) => (
                <tr key={i}>
                  <td>{t.turn}</td>
                  <td className="mono">{t.name}</td>
                  <td>
                    <Badge tone={codeTone(t.code, t.ok)}>{t.code}</Badge>
                    {t.duplicate && <Badge>duplicate</Badge>}
                  </td>
                  <td className="num">{t.duration_ms}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <Empty>No tool calls yet.</Empty>
        )
      )}
    </Card>
  );
}
