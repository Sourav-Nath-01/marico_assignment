"""LLM providers: the Anthropic request shape and error mapping (with a fake client - no network, no cost),
response validation, the scripted provider and the agent settings.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest

from app.agent.anthropic_provider import FALLBACK_BETA, AnthropicProvider
from app.agent.provider import (
    ProviderError,
    ProviderErrorCode,
    ProviderRequest,
    ProviderResponse,
    echo_content,
    validate_response,
)
from app.agent.scripted_provider import ScriptedProvider, call, refuse, say
from app.agent.settings import SETUP_INSTRUCTIONS, AgentSettings, credential_source, get_agent_settings
from app.agent.tools import MAX_STRICT_TOOLS, api_tool_definitions

REQUEST = ProviderRequest(system="You are a test.", messages=[{"role": "user", "content": "hi"}],
                          tools=api_tool_definitions(), max_tokens=512)
HTTP_REQUEST = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


class Block:
    def __init__(self, **data: Any) -> None:
        self._data = data

    def to_dict(self) -> dict[str, Any]:
        return dict(self._data)


def api_response(*blocks: Block, stop_reason: str = "end_turn", category: str | None = None,
                 iterations: list[Any] | None = None, model: str = "claude-opus-5-5") -> Any:
    response = SimpleNamespace(
        content=list(blocks), stop_reason=stop_reason, model=model,
        usage=SimpleNamespace(input_tokens=120, output_tokens=30, cache_read_input_tokens=100,
                              cache_creation_input_tokens=20, iterations=iterations),
        stop_details=SimpleNamespace(category=category) if category else None)
    response._request_id = "req_test_1"
    return response


class FakeClient:
    """Records create() calls; answers with a canned response or raises."""

    def __init__(self, result: Any) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.messages = SimpleNamespace(create=lambda **kw: self._create("messages", kw))
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: self._create("beta", kw)))
        self._result = result

    def _create(self, endpoint: str, kwargs: dict[str, Any]) -> Any:
        self.calls.append((endpoint, kwargs))
        if isinstance(self._result, BaseException):
            raise self._result
        return self._result


def provider(result: Any, **settings: Any) -> tuple[AnthropicProvider, FakeClient]:
    client = FakeClient(result)
    return AnthropicProvider(AgentSettings(**settings), client=client), client


# ---------------------------------------------------------------------- request shape


def test_request_uses_auto_tool_choice_strict_tools_and_no_forced_choice():
    p, client = provider(api_response(Block(type="text", text="Namaste")))
    p.complete(REQUEST)
    endpoint, kwargs = client.calls[0]
    assert endpoint == "messages"                                 # refusal fallbacks are off by default
    assert "betas" not in kwargs and "fallbacks" not in kwargs
    assert kwargs["tool_choice"] == {"type": "auto"}
    assert kwargs["tools"] == list(REQUEST.tools)
    assert all(t["strict"] is bool(t["input_schema"]["properties"]) for t in kwargs["tools"])
    assert sum(t["strict"] for t in kwargs["tools"]) <= MAX_STRICT_TOOLS
    assert kwargs["model"] == "claude-opus-5-5" and kwargs["max_tokens"] == 512
    assert kwargs["system"] == [{"type": "text", "text": "You are a test."}]
    assert kwargs["output_config"] == {"effort": "low"}
    assert "thinking" not in kwargs and "temperature" not in kwargs
    assert kwargs["cache_control"] == {"type": "ephemeral"}


def test_refusal_fallbacks_are_opt_in_and_use_the_beta_endpoint():
    p, client = provider(api_response(Block(type="text", text="Namaste")), refusal_fallbacks=True)
    p.complete(REQUEST)
    endpoint, kwargs = client.calls[0]
    assert endpoint == "beta" and kwargs["betas"] == [FALLBACK_BETA] and kwargs["fallbacks"] == "default"
    assert kwargs["model"] == "claude-opus-5-5" and kwargs["tool_choice"] == {"type": "auto"}


def test_a_fallback_response_records_both_models_the_trigger_and_the_usage_of_every_attempt(monkeypatch, caplog):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-SECRET-never-logged")
    attempts = [SimpleNamespace(type="message", model="claude-opus-5-5", input_tokens=900, output_tokens=0,
                                cache_read_input_tokens=0, cache_creation_input_tokens=0),
                SimpleNamespace(type="fallback_message", model="claude-opus-5", input_tokens=950, output_tokens=40,
                                cache_read_input_tokens=10, cache_creation_input_tokens=5)]
    blocks = (Block(type="fallback", **{"from": {"model": "claude-opus-5-5"}, "to": {"model": "claude-opus-5"},
                                        "trigger": {"type": "refusal", "category": "cyber"}}),
              Block(type="text", text="Namaste"))
    p, _ = provider(api_response(*blocks, iterations=attempts, model="claude-opus-5"), refusal_fallbacks=True)
    with caplog.at_level("INFO", logger="app.agent.provider"):
        response = p.complete(REQUEST)
    assert response.served_by_fallback is True and response.attempts == 2 and response.fallback_trigger == "cyber"
    assert (response.requested_model, response.model) == ("claude-opus-5-5", "claude-opus-5")
    assert (response.usage.input_tokens, response.usage.output_tokens, response.usage.cache_read_input_tokens,
            response.usage.cache_creation_input_tokens) == (1850, 40, 10, 5)     # both attempts, not only the last
    assert response.latency_ms >= 0
    line = caplog.text
    assert "requested_model=claude-opus-5-5 served_model=claude-opus-5 fallback_used=True" in line
    assert "fallback_trigger=cyber attempts=2" in line and "input_tokens=1850" in line
    assert "SECRET" not in line and "sk-ant" not in line and "Namaste" not in line


def test_without_a_fallback_the_response_names_the_requested_model():
    p, _ = provider(api_response(Block(type="text", text="ok")))
    response = p.complete(REQUEST)
    assert response.served_by_fallback is False and response.attempts == 1 and response.fallback_trigger is None
    assert response.requested_model == response.model == "claude-opus-5-5"


def test_without_fallbacks_the_plain_endpoint_is_used():
    p, client = provider(api_response(Block(type="text", text="ok")), refusal_fallbacks=False, prompt_caching=False,
                         effort="medium", model="claude-sonnet-5-5")
    p.complete(REQUEST)
    endpoint, kwargs = client.calls[0]
    assert endpoint == "messages" and "betas" not in kwargs and "fallbacks" not in kwargs
    assert "cache_control" not in kwargs and kwargs["output_config"] == {"effort": "medium"}
    assert kwargs["model"] == "claude-sonnet-5-5"


def test_response_blocks_usage_and_metadata_are_converted():
    blocks = (Block(type="thinking", thinking="", signature="sig"), Block(type="text", text="Checking."),
              Block(type="tool_use", id="toolu_1", name="check_inventory", input={"sku_id": "P001",
                                                                                 "requested_units": 5}))
    p, _ = provider(api_response(*blocks, stop_reason="tool_use",
                                 iterations=[SimpleNamespace(type="message"), SimpleNamespace(type="fallback_message")]))
    response = p.complete(REQUEST)
    assert [b["type"] for b in response.content] == ["thinking", "text", "tool_use"]
    assert response.content[0]["signature"] == "sig"                 # kept to be sent back unchanged
    assert (response.stop_reason, response.request_id, response.model) == ("tool_use", "req_test_1",
                                                                          "claude-opus-5-5")
    assert (response.usage.input_tokens, response.usage.output_tokens, response.usage.cache_read_input_tokens,
            response.usage.cache_creation_input_tokens) == (120, 30, 100, 20)
    assert response.served_by_fallback is True


def test_refusal_category_is_read():
    p, _ = provider(api_response(stop_reason="refusal", category="cyber"))
    response = p.complete(REQUEST)
    assert (response.stop_reason, response.refusal_category) == ("refusal", "cyber")


def test_an_unexpected_response_shape_is_reported_as_malformed():
    p, _ = provider(SimpleNamespace(content=[object()], stop_reason="end_turn", model="m", usage=None))
    with pytest.raises(ProviderError) as info:
        p.complete(REQUEST)
    assert info.value.code is ProviderErrorCode.MALFORMED_RESPONSE


def _status(cls: type, status: int) -> Exception:
    return cls("error", response=httpx2.Response(status, request=HTTP_REQUEST), body=None)


@pytest.mark.parametrize("exc, code, retryable", [
    (anthropic.APITimeoutError(request=HTTP_REQUEST), ProviderErrorCode.TIMEOUT, True),
    (anthropic.APIConnectionError(request=HTTP_REQUEST), ProviderErrorCode.CONNECTION, True),
    (_status(anthropic.RateLimitError, 429), ProviderErrorCode.RATE_LIMITED, True),
    (_status(anthropic.OverloadedError, 529), ProviderErrorCode.OVERLOADED, True),
    (_status(anthropic.InternalServerError, 500), ProviderErrorCode.SERVER_ERROR, True),
    (_status(anthropic.AuthenticationError, 401), ProviderErrorCode.AUTHENTICATION, False),
    (_status(anthropic.PermissionDeniedError, 403), ProviderErrorCode.PERMISSION, False),
    (_status(anthropic.BadRequestError, 400), ProviderErrorCode.BAD_REQUEST, False),
    (_status(anthropic.APIStatusError, 418), ProviderErrorCode.HTTP_ERROR, False),
    (TypeError('"Could not resolve authentication method. Expected one of api_key, auth_token, or credentials"'),
     ProviderErrorCode.NOT_CONFIGURED, False),
    (TypeError("create() got an unexpected keyword argument 'x'"), ProviderErrorCode.BAD_REQUEST, False),
])
def test_sdk_errors_are_mapped(exc, code, retryable):
    p, _ = provider(exc)
    with pytest.raises(ProviderError) as info:
        p.complete(REQUEST)
    assert info.value.code is code and info.value.retryable is retryable


def test_a_rejected_request_logs_the_api_error_message(caplog):
    body = {"type": "error", "error": {"type": "invalid_request_error", "message": "messages.2: bad field"}}
    exc = anthropic.BadRequestError("error", response=httpx2.Response(400, request=HTTP_REQUEST), body=body)
    p, _ = provider(exc)
    with caplog.at_level("WARNING", logger="app.agent.provider"), pytest.raises(ProviderError):
        p.complete(REQUEST)
    assert "api_error_type=invalid_request_error" in caplog.text
    assert "api_error_message='messages.2: bad field'" in caplog.text


def test_the_real_client_is_built_without_any_request(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    p = AnthropicProvider(AgentSettings(timeout_seconds=7, max_retries=1))
    assert isinstance(p._client, anthropic.Anthropic)
    assert p._client.max_retries == 1


# ---------------------------------------------------------------------- validation and echo


@pytest.mark.parametrize("content, stop", [
    ([{"type": "text"}], "end_turn"),
    ([{"text": "no type"}], "end_turn"),
    ([{"type": "tool_use", "name": "end_call", "input": {}}], "tool_use"),
    ([{"type": "tool_use", "id": "a", "input": {}}], "tool_use"),
    ([{"type": "tool_use", "id": "a", "name": "x", "input": {}}, {"type": "tool_use", "id": "a", "name": "y",
                                                                   "input": {}}], "tool_use"),
    ([{"type": "text", "text": "hi"}], "tool_use"),
    ([{"type": "text", "text": "hi"}], "made_up_reason"),
    ("not a list", "end_turn"),
])
def test_malformed_responses_are_rejected(content, stop):
    with pytest.raises(ProviderError) as info:
        validate_response(ProviderResponse(content=content, stop_reason=stop))
    assert info.value.code is ProviderErrorCode.MALFORMED_RESPONSE


def test_echo_drops_the_declined_attempt_before_a_fallback_block():
    content = [{"type": "thinking", "thinking": "", "signature": "a"},
               {"type": "tool_use", "id": "t1", "name": "end_call", "input": {}},
               {"type": "text", "text": "partial"},
               {"type": "fallback", "model": "x"},
               {"type": "thinking", "thinking": "", "signature": "b"},
               {"type": "text", "text": "final"}]
    assert [b["type"] for b in echo_content(content)] == ["text", "fallback", "thinking", "text"]
    plain = [{"type": "thinking", "thinking": "", "signature": "a"}, {"type": "text", "text": "x"}]
    assert echo_content(plain) == plain


# ---------------------------------------------------------------------- scripted provider


def test_scripted_provider_plays_back_records_and_runs_out():
    script = [call("end_call", reason="COMPLETED"), say("Bye"), refuse("cyber"),
              ProviderError(ProviderErrorCode.TIMEOUT, "slow"), lambda request: say(f"{len(request.messages)}")]
    p = ScriptedProvider(script)
    assert p.complete(REQUEST).stop_reason == "tool_use"
    assert p.complete(REQUEST).stop_reason == "end_turn"
    assert p.complete(REQUEST).refusal_category == "cyber"
    with pytest.raises(ProviderError):
        p.complete(REQUEST)
    assert p.complete(REQUEST).content[-1]["text"] == "1"
    with pytest.raises(ProviderError) as info:
        p.complete(REQUEST)
    assert info.value.code is ProviderErrorCode.SCRIPT_EXHAUSTED
    assert len(p.requests) == 6 and p.requests[0]["messages"] == [{"role": "user", "content": "hi"}]
    assert p.requests[0]["messages"] is not REQUEST.messages                    # a deep copy


# ---------------------------------------------------------------------- settings and credentials


def test_settings_from_the_environment(monkeypatch):
    monkeypatch.setenv("MARICO_AGENT_MODEL", "claude-sonnet-5-5")
    monkeypatch.setenv("MARICO_AGENT_EFFORT", "medium")
    monkeypatch.setenv("MARICO_AGENT_MAX_TOOL_ROUNDS", "5")
    monkeypatch.setenv("MARICO_AGENT_REFUSAL_FALLBACKS", "0")
    monkeypatch.setenv("MARICO_AGENT_STATE_NOTES", "user_text")
    settings = get_agent_settings()
    assert (settings.model, settings.effort, settings.max_tool_rounds, settings.refusal_fallbacks,
            settings.state_note_mode) == ("claude-sonnet-5-5", "medium", 5, False, "user_text")


def test_refusal_fallbacks_are_off_unless_explicitly_enabled(monkeypatch):
    for name in ("MARICO_AGENT_REFUSAL_FALLBACKS", "MARICO_AGENT_MODEL"):
        monkeypatch.delenv(name, raising=False)
    assert AgentSettings().refusal_fallbacks is False and get_agent_settings().refusal_fallbacks is False
    monkeypatch.setenv("MARICO_AGENT_REFUSAL_FALLBACKS", "1")
    assert get_agent_settings().refusal_fallbacks is True
    monkeypatch.setenv("MARICO_AGENT_MODEL", "claude-sonnet-5-5")
    assert get_agent_settings().model == "claude-sonnet-5-5"          # the model stays configurable


@pytest.mark.parametrize("name, value", [
    ("MARICO_AGENT_EFFORT", "turbo"), ("MARICO_AGENT_MAX_TOOL_ROUNDS", "0"), ("MARICO_AGENT_MAX_TOKENS", "-5"),
    ("MARICO_AGENT_REFUSAL_FALLBACKS", "yes"), ("MARICO_AGENT_STATE_NOTES", "both"),
    ("MARICO_AGENT_LOW_CONFIDENCE", "1.5"),
])
def test_invalid_settings_are_refused(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError):
        get_agent_settings()


def test_credential_source_reports_a_name_never_a_value(monkeypatch):
    secret = "sk-ant-test-NOT-A-REAL-KEY-0123456789"
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert credential_source() is None
    monkeypatch.setenv("ANTHROPIC_API_KEY", secret)
    assert credential_source() == "ANTHROPIC_API_KEY"
    assert secret not in SETUP_INSTRUCTIONS and secret not in json.dumps(AgentSettings().__dict__)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "   ")
    assert credential_source() is None


def test_setup_instructions_lead_with_sign_in():
    assert SETUP_INSTRUCTIONS.index("ant auth login") < SETUP_INSTRUCTIONS.index("ANTHROPIC_API_KEY")
