"""Helpers for the API and voice tests: test audio, a fake Sarvam API and a counting model.

Nothing here makes a network request. The fake Sarvam API is an ``httpx.MockTransport``
handler; the "live" model is the scenario's scripted model wrapped in a request counter.
"""

from __future__ import annotations

import base64
import math
import random
from collections.abc import Callable

import httpx

from app.agent.provider import ProviderRequest, ProviderResponse

FAKE_SARVAM_KEY = "sk_test_NOT-A-REAL-SARVAM-KEY-api-0001"
FAKE_ANTHROPIC_KEY = "sk-ant-test-NOT-A-REAL-ANTHROPIC-KEY-0001"


def wav(samples: list[int], rate: int = 16000) -> bytes:
    from app.voice.audio import wav_bytes
    return wav_bytes(samples, rate)


def tone(seconds: float = 1.0, rate: int = 16000, frequency: float = 440.0) -> bytes:
    return wav([int(3000 * math.sin(2 * math.pi * frequency * i / rate)) for i in range(int(seconds * rate))], rate)


def noise(seconds: float, rate: int = 16000, seed: int = 7) -> bytes:
    """A recording whose samples are distinctive enough to search for in files afterwards."""
    rng = random.Random(seed)
    return wav([rng.randint(-12000, 12000) for _ in range(int(seconds * rate))], rate)


def silence(seconds: float = 1.0, rate: int = 16000) -> bytes:
    return wav([0] * int(seconds * rate), rate)


def stt_ok(transcript: str, language_code: str | None = "hi-IN", probability: float | None = None) -> httpx.Response:
    return httpx.Response(200, json={"request_id": "req-stt", "transcript": transcript, "language_code": language_code,
                                     "language_probability": probability, "timestamps": None,
                                     "diarized_transcript": None})


def tts_ok() -> httpx.Response:
    return httpx.Response(200, json={"request_id": "req-tts", "audios": [base64.b64encode(tone(0.3)).decode()]})


def error(status: int, message: str = "problem", code: str = "internal_server_error") -> httpx.Response:
    return httpx.Response(status, json={"error": {"message": message, "code": code, "request_id": "req-err"}})


Reply = httpx.Response | Exception | Callable[[], httpx.Response]


class FakeSarvam:
    """A fake Sarvam API. Speech-to-text answers from a queue (each answer used once);
    text-to-speech answers with ``tts`` (a response factory) every time."""

    def __init__(self, *stt: Reply, tts: Callable[[], httpx.Response] = tts_ok) -> None:
        self.stt: list[Reply] = list(stt)
        self.tts = tts
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/speech-to-text"):
            if not self.stt:
                raise AssertionError("unexpected speech-to-text request")
            item = self.stt.pop(0)
        else:
            item = self.tts
        if isinstance(item, Exception):
            raise item
        return item() if callable(item) else item

    def of(self, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith(path)]

    @property
    def stt_requests(self) -> list[httpx.Request]:
        return self.of("/speech-to-text")

    @property
    def tts_requests(self) -> list[httpx.Request]:
        return self.of("/text-to-speech")


def form_fields(request: httpx.Request) -> dict[str, str]:
    """The text fields of a multipart request body."""
    body = request.read().decode("latin-1")
    boundary = request.headers["content-type"].split("boundary=")[1]
    fields = {}
    for part in body.split("--" + boundary):
        if 'name="' in part and "filename=" not in part:
            name = part.split('name="')[1].split('"')[0]
            fields[name] = part.split("\r\n\r\n", 1)[1].rsplit("\r\n", 1)[0]
    return fields


class CountingProvider:
    """Wraps a model provider and counts its requests."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.name = inner.name
        self.model = inner.model
        self.requests = 0

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        self.requests += 1
        return self.inner.complete(request)
