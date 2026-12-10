"""Tool definitions: what the model may call, with which arguments, in which call states.

Each tool has
* a strict-mode-compatible JSON schema for the API (every object has
  ``additionalProperties: false`` and lists all properties as required; no
  numeric or length constraints, which strict mode does not support). Tools
  that take arguments are sent with ``strict: true``; the API allows at most
  ``MAX_STRICT_TOOLS`` of them per request,
* a Pydantic model that validates the arguments again in code, including the
  limits the schema cannot express,
* the call states in which the backend allows it.

What the model can NOT do through any tool: choose the retailer or distributor
(both come from the session), address an order by ID (tools act on the call's
own order), set or change a price, stock figure, order status or confirmation
record, see or supply the confirmation token, or run SQL. The arguments are
names, SKU IDs, whole quantities, enums and short text only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, StringConstraints

from app.agent.conversation_state import (
    IDENTIFIED_STATES,
    LIVE_STATES,
    ORDER_STATES,
    SELLING_STATES,
    ConversationState,
)
from app.agent.language import SUPPORTED_LANGUAGES

S = ConversationState
# The Messages API's documented "schema complexity limits" for strict tools, per request.
MAX_STRICT_TOOLS = 20
MAX_STRICT_OPTIONAL_PARAMETERS = 24
MAX_STRICT_UNION_PARAMETERS = 16
SkuId =Annotated[StrictStr, StringConstraints(pattern=r"^P\d{3}$")]


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class NoArgs(Args):
    pass


class VerifyRetailerArgs(Args):
    outcome: Literal["CONFIRMED_RETAILER", "AUTHORISED_REPRESENTATIVE", "WRONG_PARTY", "RETAILER_UNAVAILABLE"]


class PermissionArgs(Args):
    decision: Literal["GRANTED", "DECLINED"]


class ResolveProductArgs(Args):
    product_text: StrictStr = Field(min_length=1, max_length=120)


class NormalizeQuantityArgs(Args):
    sku_ids: list[SkuId] = Field(min_length=1, max_length=6)
    quantity_text: StrictStr = Field(min_length=1, max_length=120)


class SkuArgs(Args):
    sku_id: SkuId


class CheckInventoryArgs(Args):
    sku_id: SkuId
    requested_units: StrictInt | None = Field(ge=1, le=100_000)


class OrderLineArgs(Args):
    sku_id: SkuId
    quantity_units: StrictInt = Field(ge=1, le=100_000)


class OfferResponseArgs(Args):
    offer: Literal["CROSS_SELL", "RECOMMENDATION", "ALTERNATIVE"]
    sku_ids: list[SkuId] = Field(max_length=6)
    response: Literal["ACCEPTED", "DECLINED"]


class ConfirmationDecisionArgs(Args):
    decision: Literal["CONFIRM", "DECLINE", "MODIFY", "UNCLEAR"]


class CancelOrderArgs(Args):
    reason: Literal["RETAILER_CHANGED_MIND", "RETAILER_NOT_INTERESTED", "OTHER"]


class CallbackArgs(Args):
    reason: Literal["RETAILER_BUSY", "RETAILER_UNAVAILABLE", "OTHER"]
    requested_time_text: StrictStr = Field(min_length=1, max_length=200)


class ComplaintArgs(Args):
    category: Literal["WRONG_QUANTITY", "WRONG_PRODUCT", "DAMAGED_PRODUCT", "DELIVERY_DELAY", "PRICING_OR_BILLING",
                      "SERVICE", "OTHER"]
    summary: StrictStr = Field(min_length=1, max_length=500)
    retailer_reference: StrictStr | None = Field(max_length=100)


class EscalationArgs(Args):
    reason: Literal["HUMAN_REQUESTED", "COMMERCIAL_REQUEST", "AGENT_CANNOT_HELP"]
    summary: StrictStr = Field(min_length=1, max_length=500)
    callback_time_text: StrictStr | None = Field(max_length=200)


class InsightArgs(Args):
    insight_type: Literal["COMPETITOR_ACTIVITY", "RETAILER_STOCK_POSITION", "DEMAND_SIGNAL", "OTHER"]
    summary: StrictStr = Field(min_length=1, max_length=500)


class LanguageArgs(Args):
    language: Literal[SUPPORTED_LANGUAGES]  # type: ignore[valid-type]
    reason: Literal["RETAILER_REQUESTED", "RETAILER_SWITCHED"]


class EndCallArgs(Args):
    reason: Literal["COMPLETED", "RETAILER_NOT_INTERESTED", "RETAILER_BUSY", "OTHER"]


# --------------------------------------------------------------------------
# JSON schema helpers (strict-mode compatible)
# --------------------------------------------------------------------------


def _obj(**properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def _str(description: str) -> dict[str, Any]:
    return {"type": "string", "description": description}


def _enum(values: tuple[str, ...] | list[str], description: str) -> dict[str, Any]:
    return {"type": "string", "enum": list(values), "description": description}


def _int(description: str) -> dict[str, Any]:
    return {"type": "integer", "description": description}


def _nullable(schema: dict[str, Any]) -> dict[str, Any]:
    description = schema.pop("description", "")
    return {"anyOf": [schema, {"type": "null"}], "description": description}


def _sku_list(description: str) -> dict[str, Any]:
    return {"type": "array", "items": {"type": "string"}, "description": description}


SKU = _str("Catalogue SKU ID such as P001 (from resolve_product, recommendations or the order).")


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    args_model: type[Args]
    input_schema: dict[str, Any]
    allowed_states: frozenset[ConversationState]
    mutating: bool = False                  # changes the order or writes a record
    blocked_on_low_confidence: bool = False

    def api_definition(self) -> dict[str, Any]:
        # Only tools that take arguments are sent with strict: true. The Messages API accepts at
        # most MAX_STRICT_TOOLS strict tools per request and rejects the whole request (HTTP 400)
        # above that. A tool without arguments gains nothing from strict decoding: its only valid
        # input is {} and NoArgs (extra="forbid") rejects anything else before any engine runs.
        return {"name": self.name, "description": self.description, "input_schema": self.input_schema,
                "strict": bool(self.input_schema["properties"])}


_CALLBACK_STATES = frozenset({S.IDENTITY_PENDING, S.CONSENT_PENDING, S.SALES_DECLINED, S.CALLBACK_REQUESTED,
                              S.ESCALATED, *SELLING_STATES})

TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        "verify_retailer",
        "Record who answered, based ONLY on what the person just said in reply to the identity question. "
        "CONFIRMED_RETAILER: they confirmed they are the named shop/owner. AUTHORISED_REPRESENTATIVE: they "
        "said they are authorised to place orders for the shop. WRONG_PARTY: not this shop / wrong number - the "
        "call ends without sharing anything about the retailer. RETAILER_UNAVAILABLE: the right shop, but the "
        "decision maker is not available. The backend checks the reply; an unclear reply is refused.",
        VerifyRetailerArgs,
        _obj(outcome=_enum(("CONFIRMED_RETAILER", "AUTHORISED_REPRESENTATIVE", "WRONG_PARTY",
                            "RETAILER_UNAVAILABLE"), "What the person said about who they are.")),
        frozenset({S.IDENTITY_PENDING}), mutating=True),
    ToolSpec(
        "record_conversation_permission",
        "Record the retailer's answer to your question whether they have time to talk now. Ask first, in a "
        "separate turn after identity is confirmed. GRANTED only on a clear yes; busy / later / no is DECLINED "
        "(then offer a callback, do not sell).",
        PermissionArgs,
        _obj(decision=_enum(("GRANTED", "DECLINED"), "The retailer's answer.")),
        frozenset({S.CONSENT_PENDING}), mutating=True),
    ToolSpec(
        "get_retailer_context",
        "The retailer's profile and purchase-history summary (historical, not current shelf stock). Only after "
        "identity and permission. Use it to personalise briefly; never read it out as a list.",
        NoArgs, _obj(), SELLING_STATES),
    ToolSpec(
        "get_recommendations",
        "Up to three ranked replenishment suggestions with quantities, stock band and billing price, from "
        "purchase history and the distributor's stock snapshot. Mention at most one or two at a time.",
        NoArgs, _obj(), SELLING_STATES),
    ToolSpec(
        "resolve_product",
        "Map the retailer's words for a product (brand, name, pack size, nicknames) to catalogue SKUs. "
        "AMBIGUOUS means ask ONE clarifying question (pack size or product) - never pick one yourself.",
        ResolveProductArgs,
        _obj(product_text=_str("The retailer's words for the product, e.g. 'Parachute small bottle'.")),
        SELLING_STATES),
    ToolSpec(
        "normalize_quantity",
        "Turn the retailer's quantity words ('2 dozen', '10 litre', '2 boxes', '15') into whole sellable units "
        "for the given candidate SKUs. Boxes/cases/cartons are never converted (no conversion data exists): ask "
        "how many pieces. Vague amounts ('a few more') must be clarified.",
        NormalizeQuantityArgs,
        _obj(sku_ids=_sku_list("Candidate SKU IDs for the product (from resolve_product)."),
             quantity_text=_str("The retailer's quantity words.")),
        SELLING_STATES),
    ToolSpec(
        "check_inventory",
        "Units of one SKU available to reserve at the retailer's own distributor (the synthetic snapshot net of "
        "confirmed reservations). Not live stock; always say it is from the distributor's latest snapshot.",
        CheckInventoryArgs,
        _obj(sku_id=SKU, requested_units=_nullable(_int("Units the retailer wants, if known."))),
        SELLING_STATES),
    ToolSpec(
        "get_product_price",
        "Distributor billing price (the only price used for orders), MRP (reference only), selling unit and "
        "pack size of one SKU. No discounts or schemes exist.",
        SkuArgs, _obj(sku_id=SKU), SELLING_STATES),
    ToolSpec(
        "get_alternatives",
        "Other packs of the same product in stock at the retailer's distributor, for an out-of-stock or short "
        "SKU. Offer at most one relevant option, without pressure; the retailer must agree and restate a quantity.",
        SkuArgs, _obj(sku_id=SKU), SELLING_STATES),
    ToolSpec(
        "evaluate_cross_sell",
        "Whether one cross-sell suggestion is supported by this retailer's history and stock. Make at most one "
        "such suggestion per call; if the retailer declines, record it and never repeat it.",
        NoArgs, _obj(), SELLING_STATES),
    ToolSpec(
        "record_offer_response",
        "Record the retailer accepting or declining a suggestion you made (cross-sell, recommendation or "
        "alternative). Declined SKUs are not suggested again in this call.",
        OfferResponseArgs,
        _obj(offer=_enum(("CROSS_SELL", "RECOMMENDATION", "ALTERNATIVE"), "Which kind of suggestion."),
             sku_ids=_sku_list("The SKU IDs suggested."),
             response=_enum(("ACCEPTED", "DECLINED"), "The retailer's answer.")),
        SELLING_STATES, mutating=True),
    ToolSpec(
        "add_order_item",
        "Add a line to this call's draft order (created on first use for the retailer's own distributor). "
        "Quantity in whole sellable units of the SKU - normalise words first. Stock, MOQ and price are checked "
        "by the order engine; a refusal tells you what is possible. Only for SKUs the retailer asked for or agreed to.",
        OrderLineArgs, _obj(sku_id=SKU, quantity_units=_int("Whole sellable units.")),
        SELLING_STATES, mutating=True, blocked_on_low_confidence=True),
    ToolSpec(
        "update_order_item",
        "Set an existing line to a new quantity (whole sellable units). Invalidates any read-back.",
        OrderLineArgs, _obj(sku_id=SKU, quantity_units=_int("The new total units for this SKU.")),
        ORDER_STATES, mutating=True, blocked_on_low_confidence=True),
    ToolSpec(
        "remove_order_item",
        "Remove a line from the draft order. Invalidates any read-back.",
        SkuArgs, _obj(sku_id=SKU), ORDER_STATES, mutating=True, blocked_on_low_confidence=True),
    ToolSpec(
        "get_order_summary",
        "The current draft (or the order confirmed in this call): lines, quantities, billing prices, total, status.",
        NoArgs, _obj(), SELLING_STATES),
    ToolSpec(
        "prepare_order_readback",
        "Validate the whole draft and get the canonical read-back. Read it to the retailer IN FULL, every line "
        "quantity and the total as digits, in their language, and ask for an explicit confirmation. Nothing is "
        "confirmed or reserved yet.",
        NoArgs, _obj(), ORDER_STATES, mutating=True, blocked_on_low_confidence=True),
    ToolSpec(
        "record_confirmation_decision",
        "After the retailer has answered the read-back (in a later turn), record their answer: CONFIRM only for "
        "an explicit instruction to place the whole order (\"yes, confirm\", \"haan, confirm kar dijiye\"); a bare "
        "\"ok\", \"theek hai\", \"haan\" or \"yes\" is UNCLEAR. MODIFY when they want a change (\"yes, but change 10 "
        "to 15\"); DECLINE for no. UNCLEAR for anything else. The backend independently checks the answer and "
        "the read-back, and only the order engine confirms. Report exactly the result you get back.",
        ConfirmationDecisionArgs,
        _obj(decision=_enum(("CONFIRM", "DECLINE", "MODIFY", "UNCLEAR"), "The retailer's answer to the read-back.")),
        frozenset({S.AWAITING_CONFIRMATION}), mutating=True, blocked_on_low_confidence=True),
    ToolSpec(
        "cancel_draft_order",
        "Cancel this call's unconfirmed draft when the retailer no longer wants it. Nothing was reserved.",
        CancelOrderArgs,
        _obj(reason=_enum(("RETAILER_CHANGED_MIND", "RETAILER_NOT_INTERESTED", "OTHER"), "Why.")),
        ORDER_STATES, mutating=True),
    ToolSpec(
        "request_callback",
        "Record that the retailer wants to be called back, with their own words for when. A person schedules "
        "it later: never promise an exact time. Stops selling for this call.",
        CallbackArgs,
        _obj(reason=_enum(("RETAILER_BUSY", "RETAILER_UNAVAILABLE", "OTHER"), "Why."),
             requested_time_text=_str("The retailer's words for when, e.g. 'after 5 PM' or 'kal subah'.")),
        _CALLBACK_STATES, mutating=True),
    ToolSpec(
        "record_complaint",
        "Record a complaint (e.g. a previous order arrived with the wrong quantity) and escalate it to a person. "
        "Stops the sales pitch for the rest of the call. Do not argue, promise compensation or blame anyone.",
        ComplaintArgs,
        _obj(category=_enum(("WRONG_QUANTITY", "WRONG_PRODUCT", "DAMAGED_PRODUCT", "DELIVERY_DELAY",
                             "PRICING_OR_BILLING", "SERVICE", "OTHER"), "Complaint type."),
             summary=_str("One or two neutral sentences: what the retailer reported."),
             retailer_reference=_nullable(_str("Invoice or order reference the retailer mentioned, if any."))),
        frozenset(IDENTIFIED_STATES), mutating=True),
    ToolSpec(
        "escalate_to_human",
        "Hand the retailer to a human sales representative: when they ask for a person (always respect it), ask "
        "for something you cannot offer (discounts, schemes, credit, delivery dates) or you cannot help.",
        EscalationArgs,
        _obj(reason=_enum(("HUMAN_REQUESTED", "COMMERCIAL_REQUEST", "AGENT_CANNOT_HELP"), "Why."),
             summary=_str("One or two neutral sentences for the representative."),
             callback_time_text=_nullable(_str("When the retailer wants the representative to call, if stated."))),
        frozenset(IDENTIFIED_STATES), mutating=True),
    ToolSpec(
        "record_do_not_call",
        "The retailer asked not to be called again. Records a permanent do-not-call suppression, cancels this "
        "call's unconfirmed draft and ends selling. Then thank them briefly and end the call.",
        NoArgs, _obj(), LIVE_STATES, mutating=True),
    ToolSpec(
        "record_market_insight",
        "Note useful market information the retailer volunteers (competitor promotion, their stock position, "
        "demand). Unverified; never changes prices or offers.",
        InsightArgs,
        _obj(insight_type=_enum(("COMPETITOR_ACTIVITY", "RETAILER_STOCK_POSITION", "DEMAND_SIGNAL", "OTHER"),
                                "Type of information."),
             summary=_str("One or two neutral sentences.")),
        frozenset(IDENTIFIED_STATES), mutating=True),
    ToolSpec(
        "set_conversation_language",
        "Change the reply language when the retailer asks for another language or clearly switches. Context "
        "and the order are kept.",
        LanguageArgs,
        _obj(language=_enum(SUPPORTED_LANGUAGES, "The language to reply in."),
             reason=_enum(("RETAILER_REQUESTED", "RETAILER_SWITCHED"), "Why.")),
        LIVE_STATES, mutating=True),
    ToolSpec(
        "end_call",
        "End the call after your closing words in this reply. An unconfirmed draft is cancelled (nothing was "
        "reserved); a confirmed order stays confirmed.",
        EndCallArgs,
        _obj(reason=_enum(("COMPLETED", "RETAILER_NOT_INTERESTED", "RETAILER_BUSY", "OTHER"), "Why.")),
        LIVE_STATES, mutating=True),
)

TOOLS_BY_NAME: dict[str, ToolSpec] = {spec.name: spec for spec in TOOL_SPECS}


def api_tool_definitions() -> list[dict[str, Any]]:
    """The tools[] array sent on every request of a call (never changed during a call)."""
    return [spec.api_definition() for spec in TOOL_SPECS]


def tools_allowed_in(state: ConversationState) -> tuple[str, ...]:
    return tuple(spec.name for spec in TOOL_SPECS if state in spec.allowed_states)
