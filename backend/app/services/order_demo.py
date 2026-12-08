"""End-to-end order-capture demonstration on a throwaway COPY of the database.

``python -m app.services.order_demo``

The configured database is opened read-only and copied with SQLite's backup API
into a temporary directory; every scenario runs on the copy, which is deleted
afterwards. The real database is never written (its SHA-256 is printed before
and after). Real synthetic retailers and SKUs are used; every figure printed
comes from the data. No LLM, voice, network or real OMS is involved. The source
workbook is only read (scenario 6 builds a lowered snapshot in memory).
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.data.loader import (
    InventoryReconciliationError,
    load_dataset,
    parse_workbook,
    read_workbook,
    schema_matches,
    sha256_file,
)
from app.data.repository import connect
from app.domain.models import InventoryRecord, stock_status_for_units
from app.domain.orders import ConfirmationDecision, ConfirmationRequest, ReadbackResult
from app.services.oms import MockDistributorOms, process_outbox
from app.services.order_management import OrderService

ORDER_TABLES = ("orders", "order_lines", "confirmation_challenges", "inventory_reservations",
                "confirmation_idempotency", "oms_outbox", "order_events")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _show(title: str, data: Any) -> None:
    print(f"--- {title}")
    print(json.dumps(data, indent=2, ensure_ascii=False) if not isinstance(data, str) else data)


def _request(rb: ReadbackResult, key: str, decision: ConfirmationDecision = ConfirmationDecision.CONFIRM,
             **overrides: Any) -> ConfirmationRequest:
    fields = {"order_id": rb.order.order_id, "retailer_id": rb.order.retailer_id,
              "cart_version": rb.order.cart_version, "decision": decision,
              "confirmation_token": rb.confirmation_token.get_secret_value(), "idempotency_key": key}
    return ConfirmationRequest(**{**fields, **overrides})


def _brief(result: Any) -> dict[str, Any]:
    order = result.order
    brief = {"code": result.code.value, "message": result.message}
    if order is not None:
        brief |= {"order_status": order.order_status.value, "cart_version": order.cart_version,
                  "integration_status": order.integration_status.value,
                  "inventory_reserved": order.inventory_reserved}
    if getattr(result, "issues", ()):
        brief["issues"] = [i.model_dump(mode="json", exclude_none=True) for i in result.issues]
    if getattr(result, "replayed", False):
        brief["replayed"] = True
    return brief


def _counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ORDER_TABLES}


def _stock(conn: sqlite3.Connection, distributor_id: str, sku_id: str) -> dict[str, Any]:
    snapshot = conn.execute("SELECT snapshot_available_units FROM distributor_inventory "
                            "WHERE distributor_id = ? AND sku_id = ?", (distributor_id, sku_id)).fetchone()[0]
    reserved = conn.execute("SELECT COALESCE(SUM(quantity_units), 0) FROM inventory_reservations "
                            "WHERE distributor_id = ? AND sku_id = ?", (distributor_id, sku_id)).fetchone()[0]
    return {"distributor_id": distributor_id, "sku_id": sku_id, "snapshot_units (never modified)": snapshot,
            "reserved_units": reserved, "available_to_reserve_units": snapshot - reserved}


def run(conn: sqlite3.Connection, service: OrderService, workbook_path: Path) -> None:
    # 1. Successful order -------------------------------------------------------------------
    print("\n=== 1. Successful order: R039 Anand Stores (mapped distributor D004)")
    order_id = service.create_draft("R039").order.order_id
    _show("add P001 x 10", _brief(service.add_item(order_id, "P001", 10)))
    _show("add P006 x 5", _brief(service.add_item(order_id, "P006", 5)))
    _show("add P013 x 2 (D004 snapshot has 0)", _brief(service.add_item(order_id, "P013", 2)))
    rb = service.prepare_readback(order_id)
    _show("read-back text", rb.readback_text)
    _show("read-back result (token hidden)", {"code": rb.code.value, "challenge_id": rb.challenge_id,
                                             "expires_at": rb.expires_at, "cart_version": rb.order.cart_version,
                                             "confirmation_token": str(rb.confirmation_token)})
    confirmed = service.confirm(_request(rb, "demo-1-confirm"))
    _show("confirm (CONFIRM)", _brief(confirmed))
    _show("order JSON (Part 11)", service.get_order(order_id).model_dump(mode="json"))
    _show("stock after confirmation", [_stock(conn, "D004", "P001"), _stock(conn, "D004", "P006")])
    _show("cancel the confirmed order", _brief(service.cancel(order_id, reason="retailer called back")))

    # 2. Failed reservation: two retailers compete for D004's 19 units of P002 -----------------
    print("\n=== 2. Failed reservation: R038 and R040 both want P002 (D004 snapshot: 19 units)")
    first = service.create_draft("R038").order.order_id
    second = service.create_draft("R040").order.order_id
    service.add_item(first, "P002", 15)
    service.add_item(second, "P002", 10)
    first_rb, second_rb = service.prepare_readback(first), service.prepare_readback(second)
    _show("both read-backs pass the provisional check", [first_rb.code.value, second_rb.code.value])
    _show("R038 confirms 15", _brief(service.confirm(_request(first_rb, "demo-2-r038"))))
    before = _counts(conn)
    lost = service.confirm(_request(second_rb, "demo-2-r040"))
    _show("R040 confirms 10 -> rejected, nothing reserved", _brief(lost))
    after = _counts(conn)
    _show("row changes caused by the failed confirmation", {t: after[t] - before[t] for t in ORDER_TABLES})
    _show("old token after the failure", _brief(service.confirm(_request(second_rb, "demo-2-r040-retry"))))
    _show("retailer accepts the 4 available units", _brief(service.update_quantity(second, "P002", 4)))
    _show("fresh read-back + confirm", _brief(service.confirm(
        _request(service.prepare_readback(second), "demo-2-r040-again"))))
    _show("P002 stock", _stock(conn, "D004", "P002"))

    # 3. Cart change invalidates the confirmation ------------------------------------------------
    print("\n=== 3. Cart change after read-back: R037")
    order_id = service.create_draft("R037").order.order_id
    service.add_item(order_id, "P009", 6)
    rb = service.prepare_readback(order_id)
    _show("read-back at cart version", rb.order.cart_version)
    _show("retailer adds P010 x 3 before confirming", _brief(service.add_item(order_id, "P010", 3)))
    _show("confirm with the old token", _brief(service.confirm(_request(rb, "demo-3-old"))))
    fresh = service.prepare_readback(order_id)
    _show("fresh read-back text", fresh.readback_text)
    _show("confirm the fresh read-back", _brief(service.confirm(_request(fresh, "demo-3-new"))))

    # 4. Idempotent retry -------------------------------------------------------------------------
    print("\n=== 4. Idempotent retry: R036")
    order_id = service.create_draft("R036").order.order_id
    service.add_item(order_id, "P004", 12)
    rb = service.prepare_readback(order_id)
    request = _request(rb, "demo-4-call-77-confirm")
    _show("first submission", _brief(service.confirm(request)))
    before = _counts(conn)
    _show("same key, same request (response lost, client retries)", _brief(service.confirm(request)))
    _show("same key, different request", _brief(service.confirm(
        _request(rb, "demo-4-call-77-confirm", decision=ConfirmationDecision.DECLINE))))
    _show("new key, consumed token", _brief(service.confirm(_request(rb, "demo-4-call-77-second-key"))))
    _show("row changes caused by the three repeats", {t: _counts(conn)[t] - before[t] for t in ORDER_TABLES})

    # 5. OMS failure and recovery ------------------------------------------------------------------
    print("\n=== 5. Mock OMS: outage, then a lost acknowledgement, then recovery")
    oms = MockDistributorOms(fail_next=1, lose_ack_next=1)
    for attempt in (1, 2, 3):
        run_result = process_outbox(conn, oms)
        _show(f"consumer run {attempt}", [d.model_dump(mode="json", exclude_none=True)
                                          for d in run_result.deliveries])
    statuses = [tuple(r) for r in conn.execute(
        "SELECT o.order_id, o.retailer_id, o.status, x.status, x.attempts, x.external_reference "
        "FROM orders o JOIN oms_outbox x USING (order_id) ORDER BY x.created_at")]
    _show("order status vs integration status", [
        {"order_id": s[0], "retailer_id": s[1], "order_status": s[2], "outbox_status": s[3], "attempts": s[4],
         "mock_ack": s[5]} for s in statuses])
    _show("mock OMS", {"submissions": oms.submissions, "orders_held": len(oms.orders),
                       "confirmed_orders_in_db": conn.execute(
                           "SELECT COUNT(*) FROM orders WHERE status = 'CONFIRMED'").fetchone()[0]})

    # 6. Inventory refresh vs confirmed reservations (fail closed) -----------------------------------
    print("\n=== 6. Inventory refresh below confirmed reservations: D004 P002 snapshot 19 -> 12")
    _show("P002 stock before the refresh", _stock(conn, "D004", "P002"))
    dataset = parse_workbook(read_workbook(workbook_path))   # read-only; the workbook is never written
    lowered = dataclasses.replace(dataset, inventory=tuple(
        InventoryRecord(**{**r.model_dump(), "snapshot_available_units": 12,
                           "stock_status": stock_status_for_units(12)})
        if (r.distributor_id, r.sku_id) == ("D004", "P002") else r for r in dataset.inventory))
    source = {"source_file": workbook_path.name, "source_sha256": sha256_file(workbook_path)}
    before = _counts(conn)
    try:
        load_dataset(conn, lowered, **source)
    except InventoryReconciliationError as exc:
        _show("refresh rejected; the whole import was rolled back", exc.as_dict())
    else:  # pragma: no cover - would be a defect
        raise RuntimeError("the refresh below confirmed reservations was accepted")
    _show("P002 stock after the rejected refresh", _stock(conn, "D004", "P002"))
    _show("order-table row changes caused by the rejected refresh",
          {t: _counts(conn)[t] - before[t] for t in ORDER_TABLES})
    try:
        conn.execute("UPDATE distributor_inventory SET snapshot_available_units = 12, stock_status = 'Low stock' "
                     "WHERE distributor_id = 'D004' AND sku_id = 'P002'")
    except sqlite3.IntegrityError as exc:
        _show("direct SQL UPDATE to 12 -> rejected by the database trigger", str(exc))
    else:  # pragma: no cover - would be a defect
        raise RuntimeError("the direct SQL update below confirmed reservations was accepted")
    _show("re-import of the unchanged snapshot", {"changed": load_dataset(conn, dataset, **source).changed})


def main() -> int:
    settings = get_settings()
    source = settings.database_path
    print(f"source database {source} sha256 {_sha256(source)}")
    with tempfile.TemporaryDirectory(prefix="order-demo-") as tmp:
        copy = Path(tmp) / "demo.db"
        original = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
        target = sqlite3.connect(copy)
        try:
            original.backup(target)
        finally:
            target.close()
            original.close()
        conn = connect(copy)
        try:
            if not schema_matches(conn):
                print("the database is not at the current schema; run python -m app.data.migrate first")
                return 2
            run(conn, OrderService(conn, settings), settings.workbook_path)
        finally:
            conn.close()
    print(f"\nsource database sha256 {_sha256(source)} (unchanged; the demo ran on a deleted copy)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
