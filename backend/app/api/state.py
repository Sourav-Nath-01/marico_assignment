"""The console's view of one call, built from the session and the services (no SQL here).

Only selected fields are exposed. Never included: the confirmation token, the model's
instructions inside tool results (``next``), the system prompt, credentials or audio.
Runs on the agent thread (it reads the database through the services).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from app.agent.conversation_state import TERMINAL_STATES
from app.data.repository import get_retailer

if TYPE_CHECKING:
    from app.api.calls import CallHandle

_HIDDEN_KEYS = {"next", "call_state"}


def _clean(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items() if k not in _HIDDEN_KEYS}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


def tool_events(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every tool call the agent made, in order, with its turn, arguments and (cleaned) result."""
    turn = 0
    pending: dict[str, tuple[str, dict[str, Any]]] = {}
    events: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            kind = block.get("type")
            if message["role"] == "assistant" and kind == "tool_use":
                pending[block["id"]] = (block["name"], dict(block.get("input") or {}))
            elif message["role"] == "user" and kind == "text" and str(block.get("text", "")).startswith(
                    "<retailer_utterance>"):
                turn += 1
            elif message["role"] == "user" and kind == "tool_result":
                name, arguments = pending.pop(block.get("tool_use_id"), ("unknown", {}))
                raw = block.get("content")
                try:
                    result = json.loads(raw) if isinstance(raw, str) else {}
                except ValueError:
                    result = {"code": "UNPARSEABLE"}
                events.append({"turn": turn, "name": name, "arguments": arguments,
                               "result": _clean(result) if isinstance(result, dict) else {}})
    return events


def _intelligence(events: list[dict[str, Any]], audit: list[Any]) -> dict[str, Any]:
    def last(name: str) -> dict[str, Any] | None:
        found = [e for e in events if e["name"] == name and e["result"].get("code") in ("OK", "READY", "NO_SUGGESTIONS",
                                                                                         "NOTHING_DUE")]
        return found[-1]["result"] if found else None

    context = last("get_retailer_context")
    if context is not None:
        context = {k: context.get(k) for k in ("retailer", "preferred_language", "preferred_brands",
                                               "purchase_frequency_days", "typical_order_value_inr")} | {
            "purchase_history": (context.get("purchase_history") or [])[:6]}
    recommendations = last("get_recommendations")
    sku = [{"turn": e["turn"], "text": e["arguments"].get("product_text"), "code": e["result"].get("code"),
            "matched_sku_id": e["result"].get("matched_sku_id"), "candidates": e["result"].get("candidates") or [],
            "clarify": e["result"].get("clarify"), "message": e["result"].get("message")}
           for e in events if e["name"] == "resolve_product"]
    quantities = [{"turn": e["turn"], "arguments": e["arguments"], "code": e["result"].get("code"),
                   "message": e["result"].get("message"), "result": e["result"]}
                  for e in events if e["name"] == "normalize_quantity"]
    inventory = [{"turn": e["turn"], "sku_id": e["result"].get("sku_id") or e["arguments"].get("sku_id"),
                  "product": e["result"].get("product"), "requested_units": e["arguments"].get("requested_units"),
                  "available_to_reserve_units": e["result"].get("available_to_reserve_units"),
                  "stock_band": e["result"].get("stock_band"), "outcome": e["result"].get("outcome"),
                  "code": e["result"].get("code"), "moq_units": e["result"].get("moq_units")}
                 for e in events if e["name"] == "check_inventory"]
    alternatives = [{"turn": e["turn"], "sku_id": e["arguments"].get("sku_id"), "code": e["result"].get("code"),
                     "alternatives": e["result"].get("alternatives") or e["result"].get("candidates") or []}
                    for e in events if e["name"] == "get_alternatives"]
    return {
        "retailer_context": context,
        "recommendations": recommendations and {"message": recommendations.get("message"),
                                                "suggestions": recommendations.get("suggestions") or []},
        "sku_resolution": sku,
        "quantity_checks": quantities,
        "inventory_checks": inventory,
        "alternatives": alternatives,
        "tool_calls": [{"turn": a.turn, "name": a.name, "code": a.code, "ok": a.ok, "duplicate": a.duplicate,
                        "state_after": a.state_after, "duration_ms": a.duration_ms} for a in audit],
    }


_CONFIRMATION = {
    "DRAFT": "Draft - not read back yet",
    "AWAITING_CONFIRMATION": "Read back - waiting for an explicit confirmation",
    "CONFIRMED": "Confirmed by the retailer - stock reserved",
    "CANCELLED": "Cancelled - nothing reserved",
    "EXPIRED": "Expired - nothing reserved",
    "NEEDS_REVIEW": "Needs review by a person",
}
_INTEGRATION = {
    "NOT_APPLICABLE": "Not sent (order not confirmed)",
    "PENDING_SUBMISSION": "Queued for the distributor (mock OMS); not acknowledged",
    "SUBMITTED": "Sent to the mock OMS; not acknowledged by the distributor",
    "ACKNOWLEDGED": "Acknowledged by the mock OMS",
    "SUBMISSION_FAILED_WILL_RETRY": "Last attempt failed; will retry (order stays confirmed)",
}


_DELIVERY = {
    "PENDING": "Written to the outbox in the confirmation transaction; not yet sent. Confirmed is not delivered.",
    "FAILED": "The last delivery attempt failed; it will be retried. The order stays confirmed.",
    "ACKNOWLEDGED": "Acknowledged by the mock OMS (no real distributor system is connected).",
}


def _structured_record(event: Any) -> dict[str, Any] | None:
    """The confirmed order's outbox event, exactly as stored (None before confirmation)."""
    if event is None:
        return None
    return {"event_id": event.event_id, "event_type": event.event_type, "delivery_status": event.delivery_status,
            "delivery_detail": _DELIVERY.get(event.delivery_status, event.delivery_status),
            "attempts": event.attempts, "payload_sha256": event.payload_sha256, "payload": event.payload}


def _order(view: Any, event: Any = None) -> dict[str, Any]:
    status = view.order_status.value
    integration = view.integration_status.value
    return {
        "order_id": view.order_id, "status": status, "confirmation_status": _CONFIRMATION.get(status, status),
        "integration_status": integration, "integration_detail": _INTEGRATION.get(integration, integration),
        "distributor_id": view.distributor_id, "cart_version": view.cart_version,
        "inventory_reserved": view.inventory_reserved, "confirmed_at": view.confirmed_at,
        "total_value_inr": view.total_value_inr, "price_basis": "distributor billing price (INR)",
        "lines": [{"sku_id": line.sku_id, "product_name": line.product_name, "pack_size": line.pack_size,
                   "selling_unit": line.selling_unit, "quantity_units": line.quantity_units,
                   "unit_billing_price_inr": line.unit_billing_price_inr, "line_total_inr": line.line_total_inr}
                  for line in view.lines],
        "structured_record": _structured_record(event),
    }


def build_state(handle: CallHandle) -> dict[str, Any]:
    agent = handle.agent
    session = agent.session if agent is not None else None
    start = handle.start
    retailer = get_retailer(handle.conn, handle.retailer_id) if handle.conn is not None else None
    summary = agent.records.call_summary(handle.call_id) if agent is not None and handle.call_id else None
    details = (agent.records.record_details(handle.call_id) if agent is not None and handle.call_id
               else {})
    orders = [_order(agent.orders.get_order(order_id), agent.orders.get_outbox_event(order_id))
              for order_id in (session.order_ids if session else [])] if agent is not None else []
    events = tool_events(session.messages) if session else []
    pending = session.pending_confirmation if session else None
    blocked = bool(start and start.blocked)
    if blocked:
        status = "BLOCKED"
    elif handle.ended or (session is not None and session.state in TERMINAL_STATES):
        status = "ENDED"
    else:
        status = "IN_PROGRESS"
    transcript: list[dict[str, Any]] = []
    if start and start.opening_line:
        transcript.append({"speaker": "agent", "turn": 0, "text": start.opening_line, "channel": "text",
                           "audio": handle.opening_audio})
    for entry in handle.turns:
        if entry.status == "OK" or entry.retailer_text:
            transcript.append({"speaker": "retailer", "turn": entry.turn, "text": entry.retailer_text,
                               "channel": entry.channel, "transcription": entry.transcription})
        transcript.append({"speaker": "agent", "turn": entry.turn, "text": entry.agent_text, "channel": entry.channel,
                           "status": entry.status, "audio": entry.audio, "audio_error": entry.audio_error,
                           "notices": entry.notices, "latency": entry.latency})
    script = None
    if handle.scenario is not None:
        remaining = handle.scenario.turns[handle.script_index:]
        script = {"scenario_id": handle.scenario.scenario_id, "title": handle.scenario.title,
                  "setup": handle.scenario.setup, "position": handle.script_index,
                  "total": len(handle.scenario.turns),
                  "next_line": remaining[0].says if remaining and status == "IN_PROGRESS" else None,
                  "next_confidence": remaining[0].confidence if remaining and status == "IN_PROGRESS" else None}
    exceptions = {
        "do_not_call_block": {"blocked": True, "reasons": list(start.block_reasons)} if blocked else None,
        "do_not_call_requests": details.get("contact_suppressions", []),
        "callbacks": details.get("callback_requests", []),
        "complaints": details.get("complaints", []),
        "escalations": details.get("escalations", []),
        "market_insights": details.get("market_insights", []),
    }
    return {
        "call_id": handle.call_id,
        "mode": handle.mode,
        "status": status,
        "retailer": retailer and {"retailer_id": retailer.retailer_id, "retailer_name": retailer.retailer_name,
                                  "city": retailer.city, "preferred_language": retailer.preferred_language,
                                  "distributor_id": retailer.distributor_id},
        "providers": _providers(handle),
        "conversation": {
            "state": session.state.value if session else ("DO_NOT_CALL" if blocked else None),
            "language": session.current_language if session else None,
            "identity_status": session.identity_status.value if session else None,
            "consent_status": session.consent_status.value if session else None,
            "turns": session.turn if session else 0,
            "outcome": summary.outcome if summary else None,
            "language_history": [{"turn": t, "from": a, "to": b, "reason": r}
                                 for t, a, b, r in (session.language_history if session else [])],
        },
        "script": script,
        "transcript": transcript,
        "intelligence": _intelligence(events, session.audit if session else []),
        "orders": orders,
        "current_order": orders[-1] if orders else None,
        "pending_readback": pending and {"order_id": pending.order_id, "cart_version": pending.cart_version,
                                         "language": pending.readback_language, "valid_until": pending.expires_at,
                                         "delivered": pending.delivered},
        "exceptions": exceptions,
        "metrics": session and {"llm_requests": session.metrics.llm_requests,
                                "input_tokens": session.metrics.input_tokens,
                                "output_tokens": session.metrics.output_tokens,
                                "tool_calls": session.metrics.tool_calls},
    }


def _providers(handle: CallHandle) -> list[dict[str, Any]]:
    llm = handle.llm
    # the provider's own declaration, not the call mode: what actually answers is what is shown
    simulated = llm.simulated if llm is not None else handle.mode == "SIMULATED"
    label = "SIMULATED" if simulated else "LIVE"
    out = [{"role": "llm", "label": label, "provider": llm.name if llm else None, "model": llm.model if llm else None,
            "detail": "scripted model responses from the demo script" if simulated
            else "Anthropic Messages API (paid)"}]
    for role, provider, unavailable, simulated_detail, live_detail in (
            ("stt", handle.stt, handle.stt_unavailable,
             "scripted: the demo line is used; your recording is validated, not transcribed",
             "Sarvam Saaras speech-to-text (paid)"),
            ("tts", handle.tts, handle.tts_unavailable,
             "scripted: a short chime stands in for speech; no voice is synthesised",
             "Sarvam Bulbul text-to-speech (paid)")):
        if provider is None:
            out.append({"role": role, "label": "OFF" if unavailable and "switched off" in unavailable
                        else "UNAVAILABLE", "provider": None, "model": None, "detail": unavailable or "off"})
        else:
            out.append({"role": role, "label": "SIMULATED" if provider.simulated else "LIVE",
                        "provider": provider.name, "model": provider.model,
                        "detail": simulated_detail if provider.simulated else live_detail})
    return out
