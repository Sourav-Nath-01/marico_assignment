"""Deliver confirmed orders from the transactional outbox to a MOCK distributor OMS.

No real distributor system, network call or API exists in this phase.
``MockDistributorOms`` is an in-memory stand-in used by tests and the demo.

Delivery guarantees
-------------------
* The ``ORDER_CONFIRMED`` outbox row is written in the same transaction that
  confirms the order, so a confirmed order always has exactly one outbox row
  and an outbox row always belongs to a confirmed order (schema triggers).
* Delivery is at least once. An event stays ``PENDING``/``FAILED`` until the OMS
  acknowledges it; failures increase ``attempts`` and record ``last_error``.
  Nothing is ever deleted, so a delivery failure can never lose a confirmed
  order; events that reach ``max_attempts`` are reported as exhausted for an
  operator and stay in the outbox.
* The receiver must be idempotent: the mock OMS keys orders by ``order_id`` and
  answers a repeated submission with the original acknowledgement, so a retry
  after a lost acknowledgement never creates a second order.
* The acknowledgement is recorded with a conditional update
  (``... AND status != 'ACKNOWLEDGED'``): concurrent consumers cannot record two
  acknowledgements.
* The order status never changes here. ``ACKNOWLEDGED`` means the *mock* OMS
  acknowledged receipt - not that a real distributor received or fulfilled it.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from pydantic import Field

from app.data.repository import transaction
from app.domain.base import FrozenModel
from app.domain.orders import format_timestamp, sha256_hex, utc_now

DEFAULT_MAX_ATTEMPTS = 5


class OmsError(Exception):
    """A delivery attempt failed; the event stays in the outbox for a retry."""


class OmsUnavailableError(OmsError):
    """Simulated outage: the OMS received nothing."""


class OmsAcknowledgementLostError(OmsError):
    """Simulated lost reply: the OMS accepted the order but the acknowledgement never arrived."""


class OmsRejectedError(OmsError):
    """The OMS refused the message (e.g. different content for an order it already holds)."""


@dataclass
class MockDistributorOms:
    """In-memory idempotent receiver. ``fail_next`` / ``lose_ack_next`` inject failures."""

    fail_next: int = 0
    lose_ack_next: int = 0
    orders: dict[str, dict[str, Any]] = field(default_factory=dict)
    acknowledgements: dict[str, str] = field(default_factory=dict)
    submissions: int = 0

    def submit(self, payload: dict[str, Any]) -> str:
        """Accept one ORDER_CONFIRMED message; return the acknowledgement reference."""
        self.submissions += 1
        if self.fail_next > 0:
            self.fail_next -= 1
            raise OmsUnavailableError("mock OMS unavailable (simulated outage); nothing was received")
        order_id = payload["order_id"]
        if order_id in self.orders:
            if self.orders[order_id] != payload:
                raise OmsRejectedError(f"order {order_id} was already received with different content")
            reference = self.acknowledgements[order_id]   # duplicate: same acknowledgement, no new order
        else:
            self.orders[order_id] = payload
            reference = f"MOCK-OMS-ACK-{len(self.orders):06d}"
            self.acknowledgements[order_id] = reference
        if self.lose_ack_next > 0:
            self.lose_ack_next -= 1
            raise OmsAcknowledgementLostError(
                f"mock OMS accepted {order_id} but the acknowledgement was lost (simulated)")
        return reference


class DeliveryOutcome(FrozenModel):
    event_id: str
    order_id: str
    result: Literal["ACKNOWLEDGED", "FAILED", "ALREADY_ACKNOWLEDGED"]
    attempts: int = Field(ge=0)
    external_reference: str | None = None
    error: str | None = None


class OutboxRun(FrozenModel):
    deliveries: tuple[DeliveryOutcome, ...]
    exhausted_event_ids: tuple[str, ...]   # FAILED at max_attempts: kept, reported for an operator

    @property
    def acknowledged(self) -> int:
        return sum(d.result == "ACKNOWLEDGED" for d in self.deliveries)

    @property
    def failed(self) -> int:
        return sum(d.result == "FAILED" for d in self.deliveries)


def process_outbox(
    conn: sqlite3.Connection,
    oms: MockDistributorOms,
    *,
    clock: Callable[[], datetime] = utc_now,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    limit: int = 100,
) -> OutboxRun:
    """Try to deliver every undelivered event (oldest first) once. Never holds a lock while sending."""
    if max_attempts < 1 or limit < 1:
        raise ValueError("max_attempts and limit must be at least 1")
    due = conn.execute(
        "SELECT event_id, order_id, payload_json, payload_sha256 FROM oms_outbox "
        "WHERE status IN ('PENDING', 'FAILED') AND attempts < ? ORDER BY created_at, event_id LIMIT ?",
        (max_attempts, limit),
    ).fetchall()
    deliveries = []
    for event in due:
        reference: str | None = None
        error: str | None = None
        if sha256_hex(event["payload_json"]) != event["payload_sha256"]:
            error = "payload does not match its stored SHA-256; not sent"
        else:
            try:
                reference = oms.submit(json.loads(event["payload_json"]))
            except OmsError as exc:
                error = f"{type(exc).__name__}: {exc}"
        stamp = format_timestamp(clock())
        with transaction(conn):
            if reference is not None:
                cursor = conn.execute(
                    "UPDATE oms_outbox SET status = 'ACKNOWLEDGED', attempts = attempts + 1, last_attempt_at = ?, "
                    "acknowledged_at = ?, external_reference = ? WHERE event_id = ? AND status != 'ACKNOWLEDGED'",
                    (stamp, stamp, reference, event["event_id"]),
                )
            else:
                cursor = conn.execute(
                    "UPDATE oms_outbox SET status = 'FAILED', attempts = attempts + 1, last_attempt_at = ?, "
                    "last_error = ? WHERE event_id = ? AND status != 'ACKNOWLEDGED'",
                    (stamp, error, event["event_id"]),
                )
            row = conn.execute("SELECT attempts, external_reference FROM oms_outbox WHERE event_id = ?",
                               (event["event_id"],)).fetchone()
        if cursor.rowcount == 0:
            result = "ALREADY_ACKNOWLEDGED"   # another consumer recorded the acknowledgement first
        else:
            result = "ACKNOWLEDGED" if reference is not None else "FAILED"
        deliveries.append(DeliveryOutcome(event_id=event["event_id"], order_id=event["order_id"], result=result,
                                          attempts=row["attempts"], external_reference=row["external_reference"],
                                          error=error))
    exhausted = tuple(r[0] for r in conn.execute(
        "SELECT event_id FROM oms_outbox WHERE status = 'FAILED' AND attempts >= ? ORDER BY created_at, event_id",
        (max_attempts,)))
    return OutboxRun(deliveries=tuple(deliveries), exhausted_event_ids=exhausted)
