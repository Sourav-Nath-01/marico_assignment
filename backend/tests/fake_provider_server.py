"""Fake Sarvam and Anthropic HTTP APIs on one local port, for a browser run of the LIVE code path.

THIS IS NOT A SPEECH OR LANGUAGE PROVIDER, and nothing it returns is real recognition or speech:

* ``POST /speech-to-text`` does not listen to the audio. It checks the request the way Sarvam
  would receive it (subscription-key header, multipart ``file`` with ``model``, ``mode`` and
  ``language_code``), checks that the file is a readable, non-silent WAV, records its size,
  duration, loudness and SHA-256, and answers with the demo scenario's next retailer line.
* ``POST /text-to-speech`` answers with a plain tone (a valid WAV), not speech.
* ``POST /v1/messages`` replays the scenario's scripted model in the Messages API wire format.
* ``GET /__log`` returns what was received (sizes, hashes, counts - no audio).

It lets the real demo API (real adapters, real ``anthropic`` SDK) and the real browser console run
a LIVE call end to end on one machine with nothing paid and nothing sent out:

    ../.venv/bin/python tests/fake_provider_server.py --port 8765 --scenario D01      (from backend/)

and start the API with SARVAM_BASE_URL / ANTHROPIC_BASE_URL pointing here and fake keys
(see ``frontend/scripts/e2e_live_fake.mjs``).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import itertools
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from voice_helpers import FAKE_ANTHROPIC_KEY, FAKE_SARVAM_KEY, tone

from app.agent.provider import ProviderError, ProviderRequest
from app.agent.scripted_provider import ScriptedProvider
from app.api.demos import ALL_SCENARIOS_BY_ID
from app.voice.audio import AudioRejected, validate_audio
from app.voice.settings import VoiceSettings


def multipart(body: bytes, content_type: str) -> tuple[dict[str, str], bytes | None]:
    """(text fields, file bytes) of a multipart/form-data body."""
    boundary = content_type.split("boundary=")[1].strip().strip('"').encode()
    fields: dict[str, str] = {}
    file_bytes = None
    for part in body.split(b"--" + boundary):
        if b"\r\n\r\n" not in part:
            continue
        head, content = part.split(b"\r\n\r\n", 1)
        content = content.rsplit(b"\r\n", 1)[0]
        name = head.split(b'name="')[1].split(b'"')[0].decode() if b'name="' in head else ""
        if b"filename=" in head:
            file_bytes = content
        elif name:
            fields[name] = content.decode()
    return fields, file_bytes


class FakeProviders:
    def __init__(self, scenario_id: str) -> None:
        scenario = ALL_SCENARIOS_BY_ID[scenario_id]
        self.lines = [t.says for t in scenario.turns]
        self.model = ScriptedProvider(scenario.script())
        self.lock = threading.Lock()
        self.ids = itertools.count(1)
        self.log: dict[str, Any] = {"scenario": scenario_id, "speech_to_text": [], "text_to_speech": [],
                                    "messages": [], "rejected": []}

    def speech_to_text(self, headers: Any, body: bytes) -> tuple[int, dict[str, Any]]:
        if headers.get("api-subscription-key") != FAKE_SARVAM_KEY:
            return 403, {"error": {"message": "invalid key", "code": "invalid_api_key_error"}}
        fields, audio = multipart(body, headers.get("content-type", ""))
        if audio is None:
            return 422, {"error": {"message": "file is required", "code": "invalid_request_error"}}
        entry: dict[str, Any] = {"fields": fields, "bytes": len(audio), "sha256": hashlib.sha256(audio).hexdigest()}
        try:
            clip = validate_audio(audio, "audio/wav", VoiceSettings())
            entry.update(seconds=clip.duration_seconds, sample_rate=clip.sample_rate, rms=clip.rms)
        except AudioRejected as exc:
            entry["rejected"] = exc.code
            self.log["rejected"].append(entry)
            return 400, {"error": {"message": exc.message, "code": "invalid_request_error"}}
        with self.lock:
            index = len(self.log["speech_to_text"])
            transcript = "" if clip.silent or index >= len(self.lines) else self.lines[index]
            entry["answered_with_script_line"] = index + 1 if transcript else None
            self.log["speech_to_text"].append(entry)
        return 200, {"request_id": f"fake-stt-{index + 1}", "transcript": transcript,
                     "language_code": fields.get("language_code"), "language_probability": None}

    def text_to_speech(self, headers: Any, body: bytes) -> tuple[int, dict[str, Any]]:
        if headers.get("api-subscription-key") != FAKE_SARVAM_KEY:
            return 403, {"error": {"message": "invalid key", "code": "invalid_api_key_error"}}
        request = json.loads(body)
        seconds = min(2.0, 0.4 + len(request.get("text", "")) / 120)
        with self.lock:
            self.log["text_to_speech"].append({"characters": len(request.get("text", "")),
                                               "language_code": request.get("language_code"),
                                               "model": request.get("model"), "speaker": request.get("speaker")})
        return 200, {"request_id": "fake-tts", "audios": [base64.b64encode(tone(seconds, 22050, 330.0)).decode()]}

    def messages(self, headers: Any, body: bytes) -> tuple[int, dict[str, Any]]:
        if headers.get("authorization") != f"Bearer {FAKE_ANTHROPIC_KEY}":
            return 401, {"type": "error", "error": {"type": "authentication_error", "message": "invalid key"}}
        request = json.loads(body)
        with self.lock:
            try:
                answer = self.model.complete(ProviderRequest(system=request["system"][0]["text"],
                                                             messages=request["messages"], tools=request["tools"],
                                                             max_tokens=request["max_tokens"]))
            except ProviderError as exc:
                return 500, {"type": "error", "error": {"type": "api_error", "message": f"fake model: {exc}"}}
            n = next(self.ids)
            self.log["messages"].append({"model": request["model"], "cache_control": request.get("cache_control"),
                                         "messages": len(request["messages"]), "stop_reason": answer.stop_reason})
        return 200, {"id": f"msg_fake_{n:03d}", "type": "message", "role": "assistant", "model": request["model"],
                     "content": answer.content, "stop_reason": answer.stop_reason, "stop_sequence": None,
                     "usage": {"input_tokens": 1000, "output_tokens": 30, "cache_creation_input_tokens": 0,
                               "cache_read_input_tokens": 0}}


def handler_for(fake: FakeProviders) -> type[BaseHTTPRequestHandler]:
    routes = {"/speech-to-text": fake.speech_to_text, "/text-to-speech": fake.text_to_speech,
              "/v1/messages": fake.messages}

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802 - http.server API
            if self.path == "/__log":
                self._send(200, fake.log)
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            body = self.rfile.read(int(self.headers.get("content-length", "0")))
            route = routes.get(self.path.split("?")[0])
            if route is None:
                self._send(404, {"error": f"no fake for {self.path}"})
                return
            self._send(*route(self.headers, body))

        def log_message(self, *_: Any) -> None:       # quiet: the log endpoint is the record
            pass

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="fake Sarvam + Anthropic APIs (test tooling, not providers)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--scenario", default="D01")
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler_for(FakeProviders(args.scenario)))
    print(f"fake providers on http://127.0.0.1:{args.port} replaying {args.scenario} (NOT real providers)", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
