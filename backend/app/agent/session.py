"""Per-call state held by the backend (never by the model).

The session is the trusted side of the conversation: identity and consent
status, the state machine, the active order, the confirmation token, records
created, the model-facing history and the audit trail of tool calls. The
confirmation token lives only in :class:`PendingConfirmation` as a ``SecretStr``;
it is never written into the history, a tool result, a log line or the database.

Raw conversation text is kept only in memory, for the duration of the call (the
model needs the history). Nothing here is persisted except through
:class:`app.services.call_records.CallRecords`, which stores outcomes and short
structured summaries, never a transcript.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pydantic import SecretStr

from app.agent.conversation_state import ConversationState, check_transition
from app.domain.calls import ConsentStatus, IdentityStatus
from app.domain.orders import ReadbackSummary
from app.services.call_records import CallMetrics


@dataclass
class PendingConfirmation:
    """A read-back waiting for the retailer's answer. The token never leaves the backend."""

    order_id: str
    cart_version: int
    challenge_id: str
    token: SecretStr
    expires_at: str
    readback_turn: int
    summary: ReadbackSummary
    readback_text: str = ""          # the canonical read-back in readback_language (app.agent.readback)
    readback_language: str = "English"
    delivered: bool = False          # the reply that carried the read-back reached the retailer

    def __repr__(self) -> str:       # belt and braces: SecretStr already hides the value
        return (f"PendingConfirmation(order_id={self.order_id!r}, cart_version={self.cart_version}, "
                f"challenge_id={self.challenge_id!r}, readback_turn={self.readback_turn})")


@dataclass(frozen=True)
class ToolAudit:
    """One tool call as logged: name, outcome, timing. No arguments or text are kept."""

    turn: int
    name: str
    code: str
    ok: bool
    duration_ms: int
    duplicate: bool = False
    state_after: str = ""


@dataclass
class CallSession:
    call_id: str
    retailer_id: str
    retailer_name: str
    distributor_id: str                 # from the retailer master; never from the model or the caller
    preferred_language: str             # workbook Preferred_Language
    current_language: str               # the reply language now
    calling_window: str
    system_prompt: str
    tools: list[dict[str, Any]]         # frozen tool definitions sent on every request of this call
    state: ConversationState = ConversationState.CALL_STARTED
    identity_status: IdentityStatus = IdentityStatus.PENDING
    consent_status: ConsentStatus = ConsentStatus.NOT_ASKED
    identity_turn: int | None = None
    turn: int = 0
    messages: list[dict[str, Any]] = field(default_factory=list)
    active_order_id: str | None = None
    order_ids: list[str] = field(default_factory=list)
    confirmed_order_ids: list[str] = field(default_factory=list)
    pending_confirmation: PendingConfirmation | None = None
    suppression_id: str | None = None
    callback_ids: list[str] = field(default_factory=list)
    complaint_ids: list[str] = field(default_factory=list)
    escalation_ids: list[str] = field(default_factory=list)
    insight_ids: list[str] = field(default_factory=list)
    declined_offer_skus: set[str] = field(default_factory=set)
    cross_sell_declined: bool = False
    language_history: list[tuple[int, str, str, str]] = field(default_factory=list)
    known_amounts: set[int] = field(default_factory=set)
    audit: list[ToolAudit] = field(default_factory=list)
    metrics: CallMetrics = field(default_factory=CallMetrics)
    latest_utterance: str = ""
    latest_confidence: float | None = None
    low_confidence_turn: bool = False
    consecutive_provider_failures: int = 0
    follow_up_turn: int | None = None   # a turn whose answer to the read-back was UNCLEAR (explicit follow-up due)
    fallback_responses: int = 0         # responses served by a refusal-fallback model (when fallbacks are on)
    served_models: dict[str, int] = field(default_factory=dict)   # model ID -> responses it produced
    end_reason: str | None = None
    closed_by_system: bool = False

    def transition(self, target: ConversationState) -> None:
        """Move the state machine; raises InvalidStateTransition if the move is not allowed."""
        check_transition(self.state, target)
        self.state = target

    def switch_language(self, language: str, reason: str) -> None:
        if language != self.current_language:
            self.language_history.append((self.turn, self.current_language, language, reason))
            self.current_language = language

    @property
    def identity_verified(self) -> bool:
        return self.identity_status in (IdentityStatus.CONFIRMED_RETAILER, IdentityStatus.AUTHORISED_REPRESENTATIVE)
