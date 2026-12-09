import type { CallState } from "../api";
import { Badge, Card, Empty, formatINR } from "./ui";

export function OrderPanel(props: { call: CallState | null }) {
  const order = props.call?.current_order ?? null;
  const pending = props.call?.pending_readback ?? null;
  const tone = order?.status === "CONFIRMED" ? "good" : order?.status === "AWAITING_CONFIRMATION" ? "warn" : order?.status === "CANCELLED" ? "bad" : "neutral";
  return (
    <Card title="Order" tag="E" className="order-card">
      {!order && <Empty>No order yet. Lines appear only after product, pack, quantity and stock are validated.</Empty>}
      {order && (
        <>
          <div className="order-head">
            <span className="mono">{order.order_id}</span>
            <Badge tone={tone}>{order.confirmation_status}</Badge>
          </div>
          <table className="lines">
            <thead>
              <tr>
                <th>Product</th>
                <th>Pack</th>
                <th className="num">Qty</th>
                <th className="num">Price</th>
                <th className="num">Total</th>
              </tr>
            </thead>
            <tbody>
              {order.lines.map((l) => (
                <tr key={l.sku_id}>
                  <td>
                    {l.product_name}
                    <span className="sku">{l.sku_id}</span>
                  </td>
                  <td>{l.pack_size}</td>
                  <td className="num">
                    {l.quantity_units} <span className="muted">{l.selling_unit}</span>
                  </td>
                  <td className="num">{formatINR(l.unit_billing_price_inr)}</td>
                  <td className="num">{formatINR(l.line_total_inr)}</td>
                </tr>
              ))}
            </tbody>
            <tfoot>
              <tr>
                <td colSpan={4}>Order total (distributor billing price; no discounts, taxes or schemes)</td>
                <td className="num strong">{formatINR(order.total_value_inr)}</td>
              </tr>
            </tfoot>
          </table>
          <dl className="facts compact">
            <dt>Distributor</dt>
            <dd>{order.distributor_id} (mapped; never caller-supplied)</dd>
            <dt>Stock</dt>
            <dd>{order.inventory_reserved ? "Reserved against the 2026-11-20 snapshot" : "Not reserved"}</dd>
            <dt>Distributor integration</dt>
            <dd>{order.integration_detail}</dd>
            {order.structured_record && (
              <>
                <dt>Outbox event</dt>
                <dd>
                  <span className="mono">{order.structured_record.event_id}</span>{" "}
                  <Badge tone={order.structured_record.delivery_status === "ACKNOWLEDGED" ? "good" : "warn"}>
                    {order.structured_record.delivery_status}
                  </Badge>{" "}
                  {order.structured_record.delivery_detail}
                </dd>
              </>
            )}
            {pending && (
              <>
                <dt>Read-back</dt>
                <dd>
                  {pending.language} read-back of cart v{pending.cart_version}
                  {pending.delivered ? " delivered" : ""}; needs an explicit “yes, confirm”
                </dd>
              </>
            )}
          </dl>
          {order.structured_record && (
            <details className="record">
              <summary>Structured order record sent to the distributor OMS (JSON, SHA-256 {order.structured_record.payload_sha256.slice(0, 12)}…)</summary>
              <pre className="mono">{JSON.stringify(order.structured_record.payload, null, 2)}</pre>
            </details>
          )}
          {props.call && props.call.orders.length > 1 && (
            <p className="muted small">{props.call.orders.length - 1} earlier order(s) in this call are not shown.</p>
          )}
        </>
      )}
    </Card>
  );
}
