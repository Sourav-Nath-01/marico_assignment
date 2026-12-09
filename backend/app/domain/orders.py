"""Order-management domain: statuses, transitions, result codes and immutable views.

Pure code: nothing here touches the database (see
``app.services.order_management``). Everything an agent or an integration
receives is one of the frozen models below, serialisable with
``model_dump(mode="json")``.

State machine
-------------
::

    DRAFT --prepare_readback--> AWAITING_CONFIRMATION --CONFIRM--> CONFIRMED
      ^                              |   |   |
      +---- cart change / DECLINE ---+   |   +-- mapping changed / do-not-call --> NEEDS_REVIEW
      +---- token expired / stock or price changed at confirmation
    DRAFT or AWAITING_CONFIRMATION --cancel--> CANCELLED
    DRAFT or AWAITING_CONFIRMATION --expire--> EXPIRED

CONFIRMED, CANCELLED, EXPIRED and NEEDS_REVIEW are closed: nothing in the
system changes them (database triggers enforce it). Cancelling a confirmed order
returns ``HUMAN_REVIEW_REQUIRED``; there is no automatic cancellation or stock
release.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timezone
from enum import StrEnum
from typing import Any, Literal

from pydantic import Field, SecretStr, StrictInt, StrictStr, computed_field, model_validator

from app.domain.base import FrozenModel
from app.domain.errors import InvalidTransitionError
from app.domain.inventory import SnapshotStockSemantics
from app.domain.pricing import PRICE_BASIS, PRICING_NOTE

# --------------------------------------------------------------------------
# Statuses and transitions
# --------------------------------------------------------------------------


class OrderStatus(StrEnum):
    DRAFT = "DRAFT"
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
    CONFIRMED = "CONFIRMED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"
    NEEDS_REVIEW = "NEEDS_REVIEW"


OPEN_STATUSES = frozenset({OrderStatus.DRAFT, OrderStatus.AWAITING_CONFIRMATION})
CLOSED_STATUSES = frozenset(OrderStatus) - OPEN_STATUSES

ALLOWED_TRANSITIONS: dict[OrderStatus, frozenset[OrderStatus]] = {
    OrderStatus.DRAFT: frozenset({
        OrderStatus.DRAFT, OrderStatus.AWAITING_CONFIRMATION, OrderStatus.CANCELLED,
        OrderStatus.EXPIRED, OrderStatus.NEEDS_REVIEW,
    }),
    OrderStatus.AWAITING_CONFIRMATION: frozenset({
        OrderStatus.DRAFT, OrderStatus.AWAITING_CONFIRMATION, OrderStatus.CONFIRMED,
        OrderStatus.CANCELLED, OrderStatus.EXPIRED, OrderStatus.NEEDS_REVIEW,
    }),
    OrderStatus.CONFIRMED: frozenset(),
    OrderStatus.CANCELLED: frozenset(),
    OrderStatus.EXPIRED: frozenset(),
    OrderStatus.NEEDS_REVIEW: frozenset(),
}


def require_transition(current: OrderStatus, target: OrderStatus) -> None:
    """Raise ``InvalidTransitionError`` unless ``current -> target`` is allowed."""
    if target not in ALLOWED_TRANSITIONS[OrderStatus(current)]:
        raise InvalidTransitionError(f"order status cannot change from {current} to {target}")


class IntegrationStatus(StrEnum):
    """Delivery of a confirmed order to the (mock) OMS - separate from the order status."""

    NOT_APPLICABLE = "NOT_APPLICABLE"                        # order not confirmed: nothing to send
    PENDING_SUBMISSION = "PENDING_SUBMISSION"                # queued in the outbox, not yet sent
    SUBMISSION_FAILED_WILL_RETRY = "SUBMISSION_FAILED_WILL_RETRY"
    ACKNOWLEDGED_BY_MOCK_OMS = "ACKNOWLEDGED_BY_MOCK_OMS"    # mock only: no real distributor system exists


OUTBOX_TO_INTEGRATION = {
    "PENDING": IntegrationStatus.PENDING_SUBMISSION,
    "FAILED": IntegrationStatus.SUBMISSION_FAILED_WILL_RETRY,
    "ACKNOWLEDGED": IntegrationStatus.ACKNOWLEDGED_BY_MOCK_OMS,
}


class ConfirmationDecision(StrEnum):
    """The retailer's answer to the read-back, as decided by the caller. Exact values only."""

    CONFIRM = "CONFIRM"
    DECLINE = "DECLINE"
    UNCLEAR = "UNCLEAR"


class ResultCode(StrEnum):
    # Outcomes that did what was asked.
    DRAFT_CREATED = "DRAFT_CREATED"
    LINE_ADDED = "LINE_ADDED"
    LINE_UPDATED = "LINE_UPDATED"
    LINE_REMOVED = "LINE_REMOVED"
    NO_CHANGE = "NO_CHANGE"
    READBACK_READY = "READBACK_READY"
    CONFIRMED = "CONFIRMED"
    DECLINED = "DECLINED"
    UNCLEAR = "UNCLEAR"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"
    # Refusals and outcomes that need another step.
    RETAILER_DO_NOT_CALL = "RETAILER_DO_NOT_CALL"
    ORDER_NOT_OPEN = "ORDER_NOT_OPEN"
    DUPLICATE_SKU_LINE = "DUPLICATE_SKU_LINE"
    LINE_NOT_FOUND = "LINE_NOT_FOUND"
    INVALID_QUANTITY = "INVALID_QUANTITY"
    BELOW_MOQ = "BELOW_MOQ"
    INCOMPATIBLE_UNIT = "INCOMPATIBLE_UNIT"
    INSUFFICIENT_STOCK = "INSUFFICIENT_STOCK"
    EMPTY_CART = "EMPTY_CART"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    TOKEN_MISSING = "TOKEN_MISSING"
    INVALID_TOKEN = "INVALID_TOKEN"
    CHALLENGE_NOT_ACTIVE = "CHALLENGE_NOT_ACTIVE"
    CHALLENGE_EXPIRED = "CHALLENGE_EXPIRED"
    CART_VERSION_MISMATCH = "CART_VERSION_MISMATCH"
    STOCK_CHANGED = "STOCK_CHANGED"
    PRICE_CHANGED = "PRICE_CHANGED"
    ALREADY_CONFIRMED = "ALREADY_CONFIRMED"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    HUMAN_REVIEW_REQUIRED = "HUMAN_REVIEW_REQUIRED"
    ALREADY_CLOSED = "ALREADY_CLOSED"


SUCCESS_CODES = frozenset({
    ResultCode.DRAFT_CREATED, ResultCode.LINE_ADDED, ResultCode.LINE_UPDATED, ResultCode.LINE_REMOVED,
    ResultCode.NO_CHANGE, ResultCode.READBACK_READY, ResultCode.CONFIRMED, ResultCode.DECLINED,
    ResultCode.UNCLEAR, ResultCode.CANCELLED, ResultCode.EXPIRED,
})

# Confirmation outcomes that changed state; their responses are stored for idempotent replay.
RECORDED_CONFIRMATION_CODES = frozenset({
    ResultCode.CONFIRMED, ResultCode.DECLINED, ResultCode.UNCLEAR, ResultCode.STOCK_CHANGED,
    ResultCode.PRICE_CHANGED, ResultCode.NEEDS_REVIEW, ResultCode.CHALLENGE_EXPIRED,
})

# --------------------------------------------------------------------------
# Timestamps: UTC 'YYYY-MM-DDTHH:MM:SS.mmmZ' (the form the schema CHECKs accept)
# --------------------------------------------------------------------------

_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def format_timestamp(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    moment = moment.astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def parse_timestamp(text: str) -> datetime:
    return datetime.strptime(text, _TIMESTAMP_FORMAT).replace(tzinfo=timezone.utc)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_json(data: object) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# --------------------------------------------------------------------------
# Stock available to reserve
# --------------------------------------------------------------------------


class ReservableStock(SnapshotStockSemantics):
    """Snapshot units minus units already reserved by confirmed orders, for one distributor-SKU.

    ``is_reserved`` stays False: this figure is shared and provisional. Nothing
    is held for an order until its confirmation reserves it atomically.
    """

    distributor_id: str
    sku_id: str
    snapshot_available_units: int = Field(ge=0)
    reserved_units: int = Field(ge=0)              # held by confirmed orders
    available_to_reserve_units: int = Field(ge=0)

    @model_validator(mode="after")
    def _arithmetic(self) -> ReservableStock:
        if self.available_to_reserve_units != max(0, self.snapshot_available_units - self.reserved_units):
            raise ValueError("available_to_reserve_units must equal snapshot units minus reserved units")
        return self


# --------------------------------------------------------------------------
# Views
# --------------------------------------------------------------------------


class OrderLineView(FrozenModel):
    sku_id: str
    product_name: str
    pack_size: str
    selling_unit: str
    quantity_units: int = Field(gt=0)
    unit_billing_price_inr: int = Field(gt=0)
    line_total_inr: int = Field(gt=0)

    @model_validator(mode="after")
    def _arithmetic(self) -> OrderLineView:
        if self.line_total_inr != self.quantity_units * self.unit_billing_price_inr:
            raise ValueError("line total must equal quantity x billing price")
        return self


class OrderView(FrozenModel):
    """An order as stored, with its integration status. The structured output of every operation."""

    order_id: str
    retailer_id: str
    distributor_id: str           # the retailer's mapped distributor; never caller-supplied
    order_status: OrderStatus
    integration_status: IntegrationStatus
    cart_version: int = Field(ge=0)
    lines: tuple[OrderLineView, ...]
    total_value_inr: int = Field(ge=0)
    created_at: str
    confirmed_at: str | None
    inventory_reserved: bool
    status_reason: str | None = None
    price_basis: Literal["Distributor_Billing_Price_INR"] = PRICE_BASIS
    stock_basis: Literal["synthetic_distributor_snapshot"] = "synthetic_distributor_snapshot"

    @model_validator(mode="after")
    def _consistent(self) -> OrderView:
        skus = [line.sku_id for line in self.lines]
        if len(skus) != len(set(skus)):
            raise ValueError("an order has at most one line per SKU")
        if self.total_value_inr != sum(line.line_total_inr for line in self.lines):
            raise ValueError("order total must equal the sum of line totals")
        confirmed = self.order_status is OrderStatus.CONFIRMED
        if confirmed != (self.confirmed_at is not None):
            raise ValueError("confirmed_at is set exactly when the order is CONFIRMED")
        if confirmed != self.inventory_reserved:
            raise ValueError("inventory is reserved exactly when the order is CONFIRMED")
        if confirmed == (self.integration_status is IntegrationStatus.NOT_APPLICABLE):
            raise ValueError("only a confirmed order has an integration status")
        if confirmed and not self.lines:
            raise ValueError("a confirmed order has at least one line")
        return self

    @computed_field  # type: ignore[prop-decorator]
    @property
    def pricing_note(self) -> str:
        return PRICING_NOTE


class OutboxEventView(FrozenModel):
    """A confirmed order's ORDER_CONFIRMED outbox event: its structured record for the distributor OMS.

    ``delivery_status`` is the outbox's own status. Only ``ACKNOWLEDGED`` means the (mock) OMS
    received the order; a confirmed order whose event is ``PENDING`` has not been delivered.
    """

    event_id: str
    event_type: Literal["ORDER_CONFIRMED"]
    delivery_status: Literal["PENDING", "FAILED", "ACKNOWLEDGED"]
    attempts: int = Field(ge=0)
    payload_sha256: str
    payload: dict[str, Any]


class LineIssue(FrozenModel):
    """Why one line (or the request) cannot proceed. Quantities are never adjusted silently."""

    code: ResultCode
    sku_id: str | None = None
    message: str
    requested_units: int | None = None
    moq_units: int | None = None
    stock: ReservableStock | None = None              # for INSUFFICIENT_STOCK / STOCK_CHANGED
    readback_unit_price_inr: int | None = None        # for PRICE_CHANGED
    current_unit_price_inr: int | None = None


class OperationResult(FrozenModel):
    code: ResultCode
    order: OrderView | None
    issues: tuple[LineIssue, ...] = ()
    message: str

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ok(self) -> bool:
        return self.code in SUCCESS_CODES


# --------------------------------------------------------------------------
# Read-back
# --------------------------------------------------------------------------


def _plural(unit: str, quantity: int) -> str:
    return unit if quantity == 1 else f"{unit}s"


class ReadbackLine(FrozenModel):
    sku_id: str
    product_name: str
    pack_size: str
    selling_unit: str
    quantity_units: int = Field(gt=0)
    unit_billing_price_inr: int = Field(gt=0)
    line_total_inr: int = Field(gt=0)


class ReadbackSummary(FrozenModel):
    """The canonical content read back to the retailer, built only from stored data.

    Its canonical JSON (sorted keys, no whitespace) and SHA-256 are stored with
    the confirmation challenge; confirmation compares the current prices with it.
    """

    order_id: str
    retailer_id: str
    retailer_name: str
    distributor_id: str
    cart_version: int = Field(ge=1)
    lines: tuple[ReadbackLine, ...] = Field(min_length=1)
    total_value_inr: int = Field(gt=0)
    currency: Literal["INR"] = "INR"
    price_basis: Literal["Distributor_Billing_Price_INR"] = PRICE_BASIS
    stock_snapshot_date: date

    @model_validator(mode="after")
    def _arithmetic(self) -> ReadbackSummary:
        for line in self.lines:
            if line.line_total_inr != line.quantity_units * line.unit_billing_price_inr:
                raise ValueError("line total must equal quantity x billing price")
        if self.total_value_inr != sum(line.line_total_inr for line in self.lines):
            raise ValueError("total must equal the sum of line totals")
        return self

    def canonical_json(self) -> str:
        return canonical_json(self.model_dump(mode="json"))

    def sha256(self) -> str:
        return sha256_hex(self.canonical_json())

    def text(self) -> str:
        """Deterministic read-back wording (the voice layer may translate it, never change figures)."""
        lines = [
            f"Order {self.order_id} for {self.retailer_name} ({self.retailer_id}), "
            f"supplied by your distributor {self.distributor_id}:"
        ]
        for n, line in enumerate(self.lines, start=1):
            lines.append(
                f"{n}. {line.product_name} {line.pack_size} ({line.sku_id}): "
                f"{line.quantity_units} {_plural(line.selling_unit, line.quantity_units)} "
                f"at INR {line.unit_billing_price_inr} each = INR {line.line_total_inr}"
            )
        lines.append(
            f"Total: INR {self.total_value_inr} at the distributor billing price. "
            "No discounts, taxes, schemes or delivery charges are included."
        )
        lines.append(
            f"Stock was checked against the distributor's inventory snapshot of "
            f"{self.stock_snapshot_date.isoformat()} and is reserved only when you confirm."
        )
        lines.append("Do you confirm this order?")
        return "\n".join(lines)


class PriceRefresh(FrozenModel):
    sku_id: str
    previous_unit_price_inr: int
    current_unit_price_inr: int


class ReadbackResult(FrozenModel):
    """``confirmation_token`` is returned only here, once; only its SHA-256 is stored.

    It is a ``SecretStr``: it does not appear in ``repr`` or JSON dumps. The
    caller passes ``confirmation_token.get_secret_value()`` back in the
    ``ConfirmationRequest``.
    """

    code: ResultCode
    order: OrderView | None
    summary: ReadbackSummary | None = None
    readback_text: str | None = None
    challenge_id: str | None = None
    confirmation_token: SecretStr | None = None
    expires_at: str | None = None
    price_refreshes: tuple[PriceRefresh, ...] = ()
    issues: tuple[LineIssue, ...] = ()
    message: str

    @model_validator(mode="after")
    def _ready_has_everything(self) -> ReadbackResult:
        ready = self.code is ResultCode.READBACK_READY
        parts = (self.summary, self.readback_text, self.challenge_id, self.confirmation_token, self.expires_at)
        if ready != all(p is not None for p in parts) or (not ready and any(p is not None for p in parts)):
            raise ValueError("a read-back carries a summary, text, challenge and token exactly when it is READY")
        return self


# --------------------------------------------------------------------------
# Confirmation contract (for the future voice agent)
# --------------------------------------------------------------------------


class ConfirmationRequest(FrozenModel):
    """Strict input contract for ``OrderService.confirm``.

    The caller (the future agent) must decide ``decision`` itself and send the
    exact enum value; free text such as "yes", "haan" or "ok" is rejected by
    validation. This engine never interprets speech. ``idempotency_key`` must be
    unique per confirmation submission and reused only for retries of that
    same submission.
    """

    order_id: StrictStr = Field(min_length=1)
    retailer_id: StrictStr = Field(min_length=1)
    cart_version: StrictInt = Field(ge=1)
    decision: ConfirmationDecision
    confirmation_token: StrictStr | None = None   # missing -> TOKEN_MISSING
    idempotency_key: StrictStr = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")

    def fingerprint(self) -> str:
        """SHA-256 of the request (the token enters only as its own hash)."""
        token_hash = sha256_hex(self.confirmation_token) if self.confirmation_token else None
        return sha256_hex(canonical_json({
            "order_id": self.order_id, "retailer_id": self.retailer_id, "cart_version": self.cart_version,
            "decision": self.decision.value, "token_sha256": token_hash,
        }))


class ConfirmationResult(FrozenModel):
    code: ResultCode
    order: OrderView | None
    issues: tuple[LineIssue, ...] = ()
    message: str
    requires_fresh_readback: bool
    idempotency_key: str
    replayed: bool = False   # True: the stored response of an earlier identical request

    @computed_field  # type: ignore[prop-decorator]
    @property
    def confirmed(self) -> bool:
        return self.code is ResultCode.CONFIRMED
