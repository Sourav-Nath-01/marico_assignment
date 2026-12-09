import { useMemo, useState } from "react";
import type { DemoScenario, Retailer } from "../api";
import { callingWindowStatus } from "../callingWindow";
import { Badge, Card, Empty } from "./ui";

interface Props {
  retailers: Retailer[];
  selected: Retailer | null;
  onSelect: (retailer: Retailer) => void;
  featured: DemoScenario[];
  more: DemoScenario[];
  scenarioId: string | null;
  onScenario: (scenario: DemoScenario) => void;
  disabled: boolean;
}

export function RetailerPanel(props: Props) {
  const [query, setQuery] = useState("");
  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return props.retailers.filter(
      (r) => !q || `${r.retailer_id} ${r.retailer_name} ${r.city} ${r.preferred_language}`.toLowerCase().includes(q),
    );
  }, [props.retailers, query]);
  const r = props.selected;
  const forRetailer = props.more.filter((s) => r && s.retailer_id === r.retailer_id);

  return (
    <>
      <Card title="Demo calls" tag="A">
        <ol className="demo-list">
          {props.featured.map((d) => (
            <li key={d.scenario_id}>
              <button
                className={`demo-item ${props.scenarioId === d.scenario_id ? "active" : ""}`}
                disabled={props.disabled}
                onClick={() => props.onScenario(d)}
                title={d.highlights}
              >
                <span className="demo-num">{d.number}</span>
                <span className="demo-title">{d.title}</span>
                <span className="demo-meta">{d.retailer_id}</span>
              </button>
            </li>
          ))}
        </ol>
      </Card>

      <Card title="Retailer" tag="A" className="retailer-card">
        <input
          className="search"
          placeholder="Search ID, name, city or language"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          aria-label="Search retailers"
        />
        <div className="retailer-list" role="listbox" aria-label="Retailers">
          {filtered.map((x) => (
            <button
              key={x.retailer_id}
              role="option"
              aria-selected={r?.retailer_id === x.retailer_id}
              className={`retailer-row ${r?.retailer_id === x.retailer_id ? "active" : ""}`}
              disabled={props.disabled}
              onClick={() => props.onSelect(x)}
            >
              <span className="rid">{x.retailer_id}</span>
              <span className="rname">{x.retailer_name}</span>
              {x.do_not_call && <Badge tone="bad">DNC</Badge>}
            </button>
          ))}
          {filtered.length === 0 && <Empty>No retailer matches.</Empty>}
        </div>
        {r && (
          <dl className="facts">
            <dt>Retailer</dt>
            <dd>
              {r.retailer_name} <span className="muted">({r.retailer_id})</span>
            </dd>
            <dt>City</dt>
            <dd>
              {r.city}, {r.state}
            </dd>
            <dt>Language</dt>
            <dd>
              {r.preferred_language}{" "}
              {!r.voice_language_supported && (
                <Badge tone="warn" title="Voice is verified for Hindi, English and Hinglish only">
                  no verified voice
                </Badge>
              )}
            </dd>
            <dt>Distributor</dt>
            <dd>{r.distributor_id}</dd>
            <dt>Outlet</dt>
            <dd>
              {r.outlet_type} · {r.segment}
            </dd>
            <dt>Calling window</dt>
            <dd>
              <CallingWindow window={r.calling_window} />
            </dd>
            <dt>Do not call</dt>
            <dd>
              {r.do_not_call ? (
                <Badge tone="bad">Do not call — {r.do_not_call_sources.join(", ")}</Badge>
              ) : (
                <Badge tone="good">Contactable</Badge>
              )}
            </dd>
          </dl>
        )}
        {r && forRetailer.length > 0 && (
          <div className="more-scenarios">
            <p className="label">More scripted scenarios for {r.retailer_id}</p>
            <select
              value={forRetailer.some((s) => s.scenario_id === props.scenarioId) ? props.scenarioId ?? "" : ""}
              onChange={(e) => {
                const s = forRetailer.find((x) => x.scenario_id === e.target.value);
                if (s) props.onScenario(s);
              }}
              disabled={props.disabled}
              aria-label="More scripted scenarios"
            >
              <option value="">Choose…</option>
              {forRetailer.map((s) => (
                <option key={s.scenario_id} value={s.scenario_id}>
                  {s.scenario_id} — {s.title}
                </option>
              ))}
            </select>
          </div>
        )}
      </Card>
    </>
  );
}

/** The usual window, and whether it is open now (IST). Informational: the demo does not gate calls on it. */
function CallingWindow(props: { window: string | null }) {
  const status = callingWindowStatus(props.window, new Date());
  if (!props.window) return <>—</>;
  if (!status) return <>{props.window}</>;
  return (
    <>
      {props.window} IST{" "}
      <Badge tone={status.inside ? "good" : "warn"}>{status.inside ? "open now" : "closed now"} ({status.nowIst} IST)</Badge>
      {!status.inside && (
        <div className="muted small">
          Demo calls are not gated by the calling window; a production scheduler would dial only inside it. Do-not-call is
          always enforced.
        </div>
      )}
    </>
  );
}
