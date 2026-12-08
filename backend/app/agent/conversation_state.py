"""The conversation state machine. Transitions are enforced here, in code, not by the prompt.

::

    CALL_STARTED -> IDENTITY_PENDING -> CONSENT_PENDING -> ACTIVE <-> ORDER_IN_PROGRESS <-> AWAITING_CONFIRMATION
         |               |                  |                 \\___________________|_________________/
         |               |                  +-> SALES_DECLINED          (confirmed order: back to ACTIVE)
         |               +-> CLOSED (wrong party)
         +-> DO_NOT_CALL (blocked before any conversation)

    From IDENTITY_PENDING on, the retailer can always move the call to
    CALLBACK_REQUESTED, ESCALATED (complaint / human request) or DO_NOT_CALL, and
    any non-terminal state can be CLOSED. DO_NOT_CALL and CLOSED are terminal:
    no further model call is made.

``SALES_DECLINED`` (permission to talk declined) is an addition to the
suggested list: selling stops, but a callback, complaint or do-not-call request
can still be recorded before the call closes.
"""

from __future__ import annotations

from enum import StrEnum


class ConversationState(StrEnum):
    CALL_STARTED = "CALL_STARTED"
    IDENTITY_PENDING = "IDENTITY_PENDING"
    CONSENT_PENDING = "CONSENT_PENDING"
    ACTIVE = "ACTIVE"
    ORDER_IN_PROGRESS = "ORDER_IN_PROGRESS"
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
    CALLBACK_REQUESTED = "CALLBACK_REQUESTED"
    ESCALATED = "ESCALATED"
    SALES_DECLINED = "SALES_DECLINED"
    DO_NOT_CALL = "DO_NOT_CALL"
    CLOSED = "CLOSED"


S = ConversationState
TERMINAL_STATES = frozenset({S.DO_NOT_CALL, S.CLOSED})
SELLING_STATES = frozenset({S.ACTIVE, S.ORDER_IN_PROGRESS, S.AWAITING_CONFIRMATION})
ORDER_STATES = frozenset({S.ORDER_IN_PROGRESS, S.AWAITING_CONFIRMATION})
# States after the identity question. Every path into them passes identity, except into CALLBACK_REQUESTED,
# which a person who is not the retailer may also reach ("the owner is out, call back later"). Code that needs
# a verified retailer therefore checks the session (CallSession.identity_verified), never the state alone.
IDENTIFIED_STATES = frozenset({S.CONSENT_PENDING, S.SALES_DECLINED, S.CALLBACK_REQUESTED, S.ESCALATED,
                               *SELLING_STATES})
# The retailer has spoken and the call is live.
LIVE_STATES = frozenset(S) - TERMINAL_STATES - {S.CALL_STARTED}

_EXITS = {S.CALLBACK_REQUESTED, S.ESCALATED, S.DO_NOT_CALL, S.CLOSED}
TRANSITIONS: dict[ConversationState, frozenset[ConversationState]] = {
    S.CALL_STARTED: frozenset({S.IDENTITY_PENDING, S.DO_NOT_CALL, S.CLOSED}),
    S.IDENTITY_PENDING: frozenset({S.CONSENT_PENDING, S.CALLBACK_REQUESTED, S.DO_NOT_CALL, S.CLOSED}),
    S.CONSENT_PENDING: frozenset({S.ACTIVE, S.SALES_DECLINED, *_EXITS}),
    S.ACTIVE: frozenset({S.ORDER_IN_PROGRESS, *_EXITS}),
    S.ORDER_IN_PROGRESS: frozenset({S.ACTIVE, S.AWAITING_CONFIRMATION, *_EXITS}),
    S.AWAITING_CONFIRMATION: frozenset({S.ACTIVE, S.ORDER_IN_PROGRESS, *_EXITS}),
    S.SALES_DECLINED: frozenset(_EXITS),
    S.CALLBACK_REQUESTED: frozenset({S.ESCALATED, S.DO_NOT_CALL, S.CLOSED}),
    S.ESCALATED: frozenset({S.DO_NOT_CALL, S.CLOSED}),
    S.DO_NOT_CALL: frozenset({S.CLOSED}),
    S.CLOSED: frozenset(),
}


class InvalidStateTransition(RuntimeError):
    """A requested state change that the state machine does not allow."""


def check_transition(current: ConversationState, target: ConversationState) -> None:
    """Raise unless ``current -> target`` is allowed (staying in the same state always is)."""
    if target != current and target not in TRANSITIONS[current]:
        raise InvalidStateTransition(f"the call cannot move from {current} to {target}")
