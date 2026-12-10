"""Central configuration: defaults, overrides, validation, the .env.example contract and secrecy."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.agent.anthropic_provider import anthropic_credential_resolvable
from app.agent.settings import DEFAULT_MODEL, AgentSettings, get_agent_settings
from app.api import server
from app.api.settings import ApiSettings
from app.settings import SECRET_VARIABLES, VARIABLES, ConfigurationError, describe, load_settings, main
from app.voice.settings import VoiceSettings

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "backend" / "app"
FAKE_KEYS = {"ANTHROPIC_API_KEY": "sk-ant-test-NOT-A-REAL-KEY-settings-01",
             "SARVAM_API_KEY": "sk_test_NOT-A-REAL-SARVAM-KEY-settings-01"}


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch, tmp_path):
    for name in (*VARIABLES, *SECRET_VARIABLES, "ANTHROPIC_PROFILE", "ANTHROPIC_CONFIG_DIR", "ANTHROPIC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))       # no `ant auth login` profile on disk


def test_defaults_are_the_documented_ones():
    s = load_settings()
    assert (s.agent.model, s.agent.effort, s.agent.max_tokens, s.agent.timeout_seconds, s.agent.max_retries) == \
        (DEFAULT_MODEL, "low", 4096, 30.0, 2) and DEFAULT_MODEL == "claude-opus-5-5"
    assert (s.agent.max_tool_rounds, s.agent.max_tools_per_response, s.agent.low_confidence_threshold) == (8, 6, 0.6)
    assert s.agent.prompt_caching is True and s.agent.refusal_fallbacks is False
    assert (s.voice.stt_model, s.voice.tts_model, s.voice.tts_speaker, s.voice.tts_sample_rate) == \
        ("saaras:v4", "bulbul:v3", "shubh", 22050)
    assert (s.voice.timeout_seconds, s.voice.max_retries, s.voice.max_audio_seconds, s.voice.min_audio_seconds) == \
        (20.0, 2, 30.0, 0.3)
    assert s.api == ApiSettings()
    assert s.api.live_enabled is False and s.api.max_active_calls == 8 and s.api.idle_timeout_seconds == 1800


def test_empty_variables_mean_the_defaults(monkeypatch):
    for name in VARIABLES:
        monkeypatch.setenv(name, "")
    s = load_settings()
    assert s.agent == AgentSettings() and s.voice == VoiceSettings() and s.api == ApiSettings()


def test_overrides_are_applied(monkeypatch):
    for name, value in {"MARICO_AGENT_MODEL": "claude-sonnet-5-5", "MARICO_AGENT_EFFORT": "medium",
                        "MARICO_AGENT_MAX_TOKENS": "2048", "MARICO_AGENT_TIMEOUT_SECONDS": "45",
                        "SARVAM_STT_MODEL": "saaras:v3", "SARVAM_TTS_MODEL": "bulbul:v4-flash",
                        "SARVAM_TTS_SPEAKER": "anushka", "MARICO_LIVE_MODE": "1", "MARICO_API_PORT": "8100",
                        "MARICO_API_MAX_ACTIVE_CALLS": "4", "MARICO_API_IDLE_TIMEOUT_SECONDS": "600"}.items():
        monkeypatch.setenv(name, value)
    s = load_settings()
    assert (s.agent.model, s.agent.effort, s.agent.max_tokens, s.agent.timeout_seconds) == \
        ("claude-sonnet-5-5", "medium", 2048, 45.0)
    assert (s.voice.stt_model, s.voice.tts_model, s.voice.tts_speaker) == ("saaras:v3", "bulbul:v4-flash", "anushka")
    assert (s.api.live_enabled, s.api.port, s.api.max_active_calls, s.api.idle_timeout_seconds) == (True, 8100, 4, 600)


@pytest.mark.parametrize(("name", "value"), [
    ("MARICO_AGENT_MODEL", "gpt-4o"), ("MARICO_AGENT_MODEL", "Claude Opus"), ("MARICO_AGENT_MODEL", "claude-"),
    ("MARICO_AGENT_EFFORT", "extreme"), ("MARICO_AGENT_MAX_TOKENS", "200000"), ("MARICO_AGENT_MAX_TOKENS", "abc"),
    ("MARICO_AGENT_TIMEOUT_SECONDS", "0"), ("MARICO_AGENT_TIMEOUT_SECONDS", "slow"), ("MARICO_AGENT_MAX_RETRIES", "9"),
    ("MARICO_AGENT_MAX_TOOL_ROUNDS", "50"), ("MARICO_AGENT_LOW_CONFIDENCE", "0.01"),
    ("MARICO_AGENT_LOW_CONFIDENCE", "0.99"), ("MARICO_AGENT_PROMPT_CACHING", "yes"),
    ("SARVAM_STT_MODEL", "whisper-1"), ("SARVAM_STT_MODEL", "saarika:v2.5"), ("SARVAM_TTS_MODEL", "bulbul"),
    ("SARVAM_TTS_MODEL", "eleven-v2"), ("SARVAM_TTS_SPEAKER", "Shubh Voice"), ("SARVAM_TTS_SAMPLE_RATE", "12345"),
    ("SARVAM_TTS_PACE", "3"), ("SARVAM_TIMEOUT_SECONDS", "fast"), ("SARVAM_MAX_RETRIES", "2.5"),
    ("SARVAM_BASE_URL", "api.sarvam.ai"), ("SARVAM_HINGLISH_TTS_LANGUAGE", "ta-IN"),
    ("MARICO_VOICE_MAX_AUDIO_SECONDS", "60"), ("MARICO_VOICE_MIN_AUDIO_SECONDS", "abc"),
    ("MARICO_LIVE_MODE", "true"), ("MARICO_LIVE_MODE", "yes"), ("MARICO_API_PERSIST", "2"),
    ("MARICO_API_PORT", "http"), ("MARICO_API_PORT", "70000"), ("MARICO_API_PORT", "²"),
    ("SARVAM_MAX_RETRIES", "²"), ("MARICO_API_MAX_ACTIVE_CALLS", "0"),
    ("MARICO_API_IDLE_TIMEOUT_SECONDS", "5"), ("MARICO_API_CORS_ORIGINS", "localhost:5173"),
    ("MARICO_BUSINESS_DATE", "yesterday"), ("MARICO_CONFIRMATION_TTL_SECONDS", "-1"),
])
def test_an_invalid_value_is_refused_with_a_message_naming_the_variable(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ConfigurationError) as caught:
        load_settings()
    message = str(caught.value)
    named = name.removeprefix("MARICO_AGENT_").lower()
    assert name in message or named in message, message


def test_every_problem_is_reported_at_once(monkeypatch):
    monkeypatch.setenv("MARICO_AGENT_MODEL", "gpt-4o")
    monkeypatch.setenv("SARVAM_TTS_MODEL", "bulbul")
    monkeypatch.setenv("MARICO_LIVE_MODE", "on")
    with pytest.raises(ConfigurationError) as caught:
        load_settings()
    assert len(caught.value.problems) == 3


def test_min_recording_must_be_shorter_than_max(monkeypatch):
    monkeypatch.setenv("MARICO_VOICE_MIN_AUDIO_SECONDS", "5")
    monkeypatch.setenv("MARICO_VOICE_MAX_AUDIO_SECONDS", "2")
    with pytest.raises(ConfigurationError, match="MIN_AUDIO_SECONDS must be shorter"):
        load_settings()


def test_the_settings_list_matches_every_variable_the_code_reads():
    read = set()
    for path in APP.rglob("*.py"):
        read |= set(re.findall(r"""["']((?:MARICO|SARVAM)_[A-Z0-9_]+)["']""", path.read_text(encoding="utf-8")))
    read -= {"MARICO_RUN_LIVE_TESTS"}
    assert read - set(VARIABLES) - set(SECRET_VARIABLES) == set()
    assert set(VARIABLES) - read == set()


def test_env_example_lists_every_setting_with_empty_secrets():
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    # as a POSIX shell reads `NAME=   # comment`: an empty value, then a comment
    assignments = {name: re.sub(r"(^|\s)#.*$", "", value).strip()
                   for name, value in re.findall(r"^([A-Z][A-Z0-9_]+)=(.*)$", example, flags=re.MULTILINE)}
    for name in (*VARIABLES, *SECRET_VARIABLES):
        assert name in assignments, f"{name} is missing from .env.example"
    for name in SECRET_VARIABLES:
        assert assignments[name] == "", f"{name} must be an empty placeholder"
    tunables = [n for n in VARIABLES if n not in ("MARICO_LIVE_MODE", "MARICO_API_PERSIST")]
    assert all(assignments[n] == "" for n in tunables), "tunable settings are empty placeholders (defaults in code)"
    assert not re.search(r"sk-ant-|sk_[a-z]+_[A-Za-z0-9]{8,}", example)


def test_describe_and_the_check_command_never_show_a_credential(monkeypatch, capsys):
    for name, value in FAKE_KEYS.items():
        monkeypatch.setenv(name, value)
    shown = "\n".join(describe(load_settings()))
    assert main([]) == 0
    printed = capsys.readouterr()
    for value in FAKE_KEYS.values():
        assert value not in shown and value not in printed.out and value not in printed.err
    assert "Anthropic credential: ANTHROPIC_API_KEY" in printed.out and "SARVAM_API_KEY: set" in printed.out


def test_the_check_command_reports_invalid_configuration_without_a_traceback(monkeypatch, capsys):
    monkeypatch.setenv("SARVAM_STT_MODEL", "whisper-1")
    assert main([]) == 2
    err = capsys.readouterr().err
    assert "SARVAM_STT_MODEL" in err and "Traceback" not in err


def test_the_server_refuses_to_start_on_invalid_configuration(monkeypatch, capsys):
    monkeypatch.setenv("MARICO_AGENT_MODEL", "not a model")
    started = []
    monkeypatch.setattr(server.uvicorn, "run", lambda *a, **k: started.append(1))
    assert server.main([]) == 2
    err = capsys.readouterr().err
    assert "MARICO_AGENT_MODEL" in err and "Traceback" not in err and started == []


def test_anthropic_credential_resolution_sends_nothing_and_shows_no_value(monkeypatch):
    assert anthropic_credential_resolvable() is False
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEYS["ANTHROPIC_API_KEY"])
    assert anthropic_credential_resolvable() is True


def test_agent_settings_validate_when_built_directly():
    with pytest.raises(ValueError, match="MARICO_AGENT_MODEL"):
        AgentSettings(model="gpt-4o")
    with pytest.raises(ValueError, match="MARICO_AGENT_LOW_CONFIDENCE"):
        AgentSettings(low_confidence_threshold=0.0)
    assert get_agent_settings() == AgentSettings()
