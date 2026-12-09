"""FastAPI application: thin routes over :class:`app.api.calls.CallManager`.

Routes hold no SQL and make no business decision; the Phase 1-4 services decide.
Errors are ``{"error": {"code", "message", "retryable", "text_fallback", "details"}}``.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from app.agent.orchestrator import AgentStartupError
from app.agent.settings import get_agent_settings
from app.api.calls import ApiError, ApiSettings, CallManager
from app.api.demos import ALL_SCENARIOS, DEMOS, DEMOS_BY_SCENARIO
from app.api.schemas import ErrorResponse, StartCallRequest, StartCallResponse, TextTurnRequest, TurnResponse
from app.config import get_settings
from app.voice.audio import ALLOWED_CONTENT_TYPES
from app.voice.settings import VoiceSettings
from app.voice.speech import STT_SELECTIONS, VOICE_LANGUAGES

log = logging.getLogger(__name__)

FRONTEND_DIST = Path(__file__).resolve().parents[3] / "frontend" / "dist"
ERRORS: dict[int | str, dict[str, Any]] = {status: {"model": ErrorResponse} for status in (404, 409, 413, 415, 422,
                                                                                            429, 502, 503, 504)}


def create_app(manager: CallManager | None = None, *, api_settings: ApiSettings | None = None) -> FastAPI:
    api = api_settings or (manager.api if manager else ApiSettings.from_env())

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if getattr(app.state, "manager", None) is None:
            app.state.manager = CallManager(get_settings(), api=api, voice=VoiceSettings.from_env(),
                                            agent_settings=get_agent_settings())
        try:
            yield
        finally:
            app.state.manager.close()

    app = FastAPI(title="Marico GT telecalling agent - demo API", version="0.5.0", lifespan=lifespan,
                  description="Turn-based voice and text demonstration of the Phase 4 agent. Not telephony.")
    app.state.manager = manager
    app.add_middleware(CORSMiddleware, allow_origins=list(api.cors_origins), allow_methods=["GET", "POST"],
                       allow_headers=["Content-Type"], allow_credentials=False)

    def calls(request: Request) -> CallManager:
        return request.app.state.manager

    @app.exception_handler(ApiError)
    async def api_error(_: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(exc.body(), status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        problems = [{"field": ".".join(str(p) for p in e.get("loc", ())), "message": e.get("msg")}
                    for e in exc.errors()]
        return JSONResponse(ApiError(422, "INVALID_REQUEST", "the request is not valid",
                                     details={"problems": problems}).body(), status_code=422)

    @app.exception_handler(AgentStartupError)
    async def startup_error(_: Request, exc: AgentStartupError) -> JSONResponse:
        return JSONResponse(ApiError(503, "AGENT_UNAVAILABLE", str(exc)).body(), status_code=503)

    @app.get("/health")
    def health(request: Request) -> dict[str, Any]:
        return calls(request).health()

    @app.get("/api/retailers")
    def retailers(request: Request) -> dict[str, Any]:
        return {"retailers": calls(request).retailers()}

    @app.get("/api/demo/scenarios")
    def scenarios() -> dict[str, Any]:
        featured = [{"number": d.number, "title": d.title, "scenario_id": d.scenario_id,
                     "retailer_id": d.scenario.retailer_id, "highlights": d.highlights,
                     "turns": len(d.scenario.turns)} for d in DEMOS]
        others = [{"scenario_id": s.scenario_id, "title": s.title, "retailer_id": s.retailer_id, "setup": s.setup,
                   "turns": len(s.turns)} for s in ALL_SCENARIOS if s.scenario_id not in DEMOS_BY_SCENARIO]
        return {"featured": featured, "more": others}

    @app.get("/api/voice/languages")
    def languages() -> dict[str, Any]:
        return {"speech_recognition": list(STT_SELECTIONS),
                "voice": [{"language": v.name, "stt_language_code": v.stt_language_code, "stt_mode": v.stt_mode,
                           "tts_language_code": v.tts_language_code, "note": v.note} for v in VOICE_LANGUAGES.values()],
                "unsupported_note": "Other Indian languages are not offered for voice: speech recognition and "
                                    "speech output have not been verified end to end for them.",
                "accepted_audio": sorted(ALLOWED_CONTENT_TYPES)}

    @app.post("/api/calls/start", response_model=StartCallResponse, responses=ERRORS)
    def start(body: StartCallRequest, request: Request) -> dict[str, Any]:
        return calls(request).start_call(body.retailer_id, body.mode, body.scenario_id, body.voice_output)

    @app.post("/api/calls/{call_id}/turn/text", response_model=TurnResponse, responses=ERRORS)
    def text_turn(call_id: str, body: TextTurnRequest, request: Request) -> dict[str, Any]:
        return calls(request).text_turn(call_id, body.text)

    @app.post("/api/calls/{call_id}/turn/audio", response_model=TurnResponse, responses=ERRORS)
    async def audio_turn(call_id: str, request: Request, audio: UploadFile = File(...),
                         language: str | None = Form(default=None)) -> dict[str, Any]:
        manager = calls(request)
        limit = manager.voice.max_audio_bytes
        try:
            data = await audio.read(limit + 1)
            content_type = audio.content_type
        finally:
            await audio.close()                     # removes any spooled temporary file
        if len(data) > limit:
            raise ApiError(413, "AUDIO_TOO_LARGE", f"the recording exceeds {limit} bytes", text_fallback=True)
        return await run_in_threadpool(manager.audio_turn, call_id, data, content_type, language)

    @app.post("/api/calls/{call_id}/end", responses=ERRORS)
    def end(call_id: str, request: Request) -> dict[str, Any]:
        return calls(request).end_call(call_id)

    @app.get("/api/calls/{call_id}/state", responses=ERRORS)
    def state(call_id: str, request: Request) -> dict[str, Any]:
        return calls(request).state(call_id)

    @app.get("/api/metrics/latency")
    def latency(request: Request) -> dict[str, Any]:
        return calls(request).latency_summary()

    if FRONTEND_DIST.is_dir():                      # serve the built console from the same origin
        app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")

        @app.get("/", include_in_schema=False)
        def console() -> FileResponse:
            return FileResponse(FRONTEND_DIST / "index.html")

    return app
