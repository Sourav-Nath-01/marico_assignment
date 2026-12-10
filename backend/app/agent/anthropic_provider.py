"""Anthropic Messages API provider (official ``anthropic`` Python SDK).

Request shape (checked against the SDK 2.18.0 signatures and the current API docs):

* ``model`` default ``claude-opus-5-5``. Thinking is always on for this model;
  ``thinking`` is omitted and ``output_config.effort`` controls depth (default
  ``low`` here, for a short time to first token on a phone call).
* ``tools`` with ``strict: true`` (schemas use ``additionalProperties: false``
  and list every property as required); ``tool_choice`` ``{"type": "auto"}`` -
  forced tool choice (``any`` / ``tool``) is rejected by this model and is never sent.
* ``system`` is one text block, frozen for the whole call, as is ``tools``: a
  thinking block's signature binds both, so neither changes mid-conversation.
  Per-turn call state is appended as a new message instead.
* Top-level ``cache_control`` (automatic prompt caching of the growing prefix).
* Refusal fallbacks are OFF by default: a safety-classifier refusal ends the turn
  as ``MODEL_REFUSAL`` (the call keeps its state; repeated failures end it in a
  controlled way). ``MARICO_AGENT_REFUSAL_FALLBACKS=1`` opts in: ``fallbacks="default"``
  with the ``server-side-fallback-2026-07-01`` beta header (only on
  ``client.beta.messages``), and the API re-runs a refused request on a fallback
  model. Each response then logs the requested and the serving model, whether a
  fallback served it and why, and the usage of every attempt: per the API,
  ``usage.iterations`` is the per-attempt record while top-level ``usage`` covers
  only the attempt that produced the message, so the attempts are summed.
* Non-streaming: replies are short. The SDK retries timeouts, 429 and 5xx
  (``max_retries``); this class maps what is left to :class:`ProviderError`.

Content blocks are converted with ``to_dict()`` (fields as returned by the API)
and sent back unchanged. The request ID is logged; prompts, replies and
credentials never are.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from app.agent.provider import (
    ProviderError,
    ProviderErrorCode,
    ProviderRequest,
    ProviderResponse,
    ProviderUsage,
)
from app.agent.settings import AgentSettings

log = logging.getLogger("app.agent.provider")

FALLBACK_BETA = "server-side-fallback-2026-07-01"


def anthropic_credential_resolvable() -> bool:
    """Whether the Anthropic SDK can resolve any credential: an environment variable, a named
    profile or the ``ant auth login`` profile on disk. The SDK resolves it when a client is
    built; no request is sent and no value is read into application code."""
    try:
        import anthropic

        client = anthropic.Anthropic(max_retries=0)
    except Exception:  # noqa: BLE001 - an unusable configuration is simply "not resolvable"
        return False
    try:
        return bool(client.api_key or client.auth_token) or client.credentials is not None
    finally:
        client.close()


class AnthropicProvider:
    name = "anthropic"
    simulated = False

    def __init__(self, settings: AgentSettings, client: Any = None) -> None:
        self._settings = settings
        self.model: str | None = settings.model
        self.configuration_problem: str | None = None
        if client is None:
            import anthropic   # imported lazily: tests and the scripted mode never need it

            try:
                client = anthropic.Anthropic(timeout=settings.timeout_seconds, max_retries=settings.max_retries)
            except anthropic.AnthropicError as exc:
                # e.g. ANTHROPIC_CONFIG_DIR or ANTHROPIC_PROFILE names a profile that does not exist.
                # The SDK's message names files and variables, never a credential value.
                self.configuration_problem = f"{type(exc).__name__}: {exc}"
                log.warning("anthropic client not configured: %s", type(exc).__name__)
        self._client = client

    def credential_available(self) -> bool:
        """Whether the SDK resolved a credential (API key, auth token or ``ant auth login`` profile).

        The SDK resolves it when the client is built, so nothing is sent to find out. A client
        that does not expose these attributes (a test double) is assumed to be configured.
        """
        if self._client is None:
            return False
        attributes = ("api_key", "auth_token", "credentials")
        if not any(hasattr(self._client, a) for a in attributes):
            return True
        return any(getattr(self._client, a, None) for a in ("api_key", "auth_token")) or \
            getattr(self._client, "credentials", None) is not None

    def request_kwargs(self, request: ProviderRequest) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": self._settings.model,
            "max_tokens": request.max_tokens,
            "system": [{"type": "text", "text": request.system}],
            "messages": list(request.messages),
            "tools": list(request.tools),
            "tool_choice": {"type": "auto"},
            "output_config": {"effort": self._settings.effort},
        }
        if self._settings.prompt_caching:
            kwargs["cache_control"] = {"type": "ephemeral"}
        if self._settings.refusal_fallbacks:
            kwargs["betas"] = [FALLBACK_BETA]
            kwargs["fallbacks"] = "default"
        return kwargs

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        import anthropic

        if self._client is None:
            raise ProviderError(ProviderErrorCode.NOT_CONFIGURED,
                                "the Anthropic client could not be configured; no request was sent")
        kwargs = self.request_kwargs(request)
        started = time.monotonic()
        endpoint = self._client.beta.messages if self._settings.refusal_fallbacks else self._client.messages
        try:
            response = endpoint.create(**kwargs)
        except anthropic.APITimeoutError as exc:          # before APIConnectionError (its base class)
            raise ProviderError(ProviderErrorCode.TIMEOUT, "the request timed out") from exc
        except anthropic.APIConnectionError as exc:
            raise ProviderError(ProviderErrorCode.CONNECTION, "could not connect to the API") from exc
        except anthropic.RateLimitError as exc:
            raise _status_error(ProviderErrorCode.RATE_LIMITED, "rate limited", exc) from exc
        except anthropic.OverloadedError as exc:           # before InternalServerError (its base class)
            raise _status_error(ProviderErrorCode.OVERLOADED, "the API is overloaded", exc) from exc
        except anthropic.InternalServerError as exc:
            raise _status_error(ProviderErrorCode.SERVER_ERROR, "API server error", exc) from exc
        except anthropic.AuthenticationError as exc:
            raise _status_error(ProviderErrorCode.AUTHENTICATION,
                                "authentication failed; check the configured credential", exc) from exc
        except anthropic.PermissionDeniedError as exc:
            raise _status_error(ProviderErrorCode.PERMISSION, "permission denied", exc) from exc
        except anthropic.BadRequestError as exc:
            raise _status_error(ProviderErrorCode.BAD_REQUEST, "the API rejected the request", exc) from exc
        except anthropic.APIStatusError as exc:
            raise _status_error(ProviderErrorCode.HTTP_ERROR, "API error", exc) from exc
        except anthropic.AnthropicError as exc:
            raise ProviderError(ProviderErrorCode.NOT_CONFIGURED,
                                f"the Anthropic client is not usable: {type(exc).__name__}") from exc
        except TypeError as exc:
            # SDK 2.x raises a plain TypeError when no credential (API key, auth token or
            # `ant auth login` profile) can be resolved, before anything is sent.
            if "authentication" in str(exc).lower():
                raise ProviderError(ProviderErrorCode.NOT_CONFIGURED,
                                    "no Anthropic credential could be resolved") from exc
            raise ProviderError(ProviderErrorCode.BAD_REQUEST, "the SDK rejected the request parameters") from exc
        latency_ms = int((time.monotonic() - started) * 1000)
        return self._convert(response, latency_ms)

    def _convert(self, response: Any, latency_ms: int) -> ProviderResponse:
        request_id = getattr(response, "_request_id", None)
        try:
            content = [block.to_dict() for block in response.content]
            usage = response.usage
            converted_usage = ProviderUsage(
                input_tokens=usage.input_tokens or 0,
                output_tokens=usage.output_tokens or 0,
                cache_read_input_tokens=getattr(usage, "cache_read_input_tokens", None) or 0,
                cache_creation_input_tokens=getattr(usage, "cache_creation_input_tokens", None) or 0,
            )
            stop_details = getattr(response, "stop_details", None)
            refusal = getattr(stop_details, "category", None) if response.stop_reason == "refusal" else None
            iterations = list(getattr(usage, "iterations", None) or [])
            served_by_fallback = any(getattr(i, "type", None) == "fallback_message" for i in iterations)
            if iterations and all(getattr(i, "input_tokens", None) is not None for i in iterations):
                converted_usage = _sum_attempts(iterations)      # every attempt, not only the one that answered
            switches = [b for b in content if b.get("type") == "fallback"]
            trigger = (switches[-1].get("trigger") or {}).get("category") if switches else None
        except (AttributeError, TypeError) as exc:
            raise ProviderError(ProviderErrorCode.MALFORMED_RESPONSE, "unexpected response shape",
                                request_id=request_id) from exc
        log.info("llm response request_id=%s requested_model=%s served_model=%s fallback_used=%s "
                 "fallback_trigger=%s attempts=%d stop_reason=%s latency_ms=%d input_tokens=%d output_tokens=%d "
                 "cache_read=%d cache_write=%d", request_id, self._settings.model, response.model,
                 served_by_fallback, trigger, max(len(iterations), 1), response.stop_reason, latency_ms,
                 converted_usage.input_tokens, converted_usage.output_tokens,
                 converted_usage.cache_read_input_tokens, converted_usage.cache_creation_input_tokens)
        return ProviderResponse(content=content, stop_reason=response.stop_reason, usage=converted_usage,
                                model=response.model, request_id=request_id, latency_ms=latency_ms,
                                refusal_category=refusal, served_by_fallback=served_by_fallback,
                                requested_model=self._settings.model, attempts=max(len(iterations), 1),
                                fallback_trigger=trigger)


def _sum_attempts(iterations: list[Any]) -> ProviderUsage:
    def total(name: str) -> int:
        return sum(getattr(i, name, None) or 0 for i in iterations)

    return ProviderUsage(input_tokens=total("input_tokens"), output_tokens=total("output_tokens"),
                         cache_read_input_tokens=total("cache_read_input_tokens"),
                         cache_creation_input_tokens=total("cache_creation_input_tokens"))


def _api_error_detail(exc: Any) -> tuple[str | None, str | None]:
    """The API's own error type and message from the response body, e.g. which request field it
    rejected. The API never echoes the credential; the message is capped at 300 characters."""
    body = getattr(exc, "body", None)
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return None, None
    kind, text = error.get("type"), error.get("message")
    return (kind if isinstance(kind, str) else None), (text[:300] if isinstance(text, str) else None)


def _status_error(code: ProviderErrorCode, message: str, exc: Any) -> ProviderError:
    request_id = getattr(exc, "request_id", None)
    status = getattr(exc, "status_code", None)
    api_type, api_message = _api_error_detail(exc)
    log.warning("llm error code=%s status=%s request_id=%s api_error_type=%s api_error_message=%r",
                code.value, status, request_id, api_type, api_message)
    return ProviderError(code, f"{message} (HTTP {status})" if status else message,
                         request_id=request_id, status_code=status)
