"""Run the demo API:  python -m app.api.server   (from backend/)

Binds to 127.0.0.1:8000 by default (MARICO_API_HOST / MARICO_API_PORT). SIMULATED mode
needs no credentials. LIVE mode is offered only with MARICO_LIVE_MODE=1; it then uses the
Anthropic credential (ANTHROPIC_API_KEY or ``ant auth login``) and SARVAM_API_KEY. The
server prints whether credentials are present, never their values.
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import sys
from pathlib import Path

import uvicorn

from app.api.app import FRONTEND_DIST, create_app
from app.data.loader import operational_schema_problem
from app.data.repository import connect
from app.settings import ConfigurationError, load_settings, provider_readiness


def database_problem(path: Path) -> str | None:
    """Why the API cannot run on ``path``, or None. Checked before the server starts.

    Without it a missing or outdated database only surfaced as a traceback from the
    server's startup hook. Nothing is created or changed here.
    """
    if not path.is_file():
        return (f"database {path} not found. Create it first, from backend/: "
                f"../.venv/bin/python -m app.data.loader")
    conn = connect(path)
    try:
        problem = operational_schema_problem(conn)
    finally:
        conn.close()
    if problem is not None:
        return (f"database {path}: {problem}. Check it with ../.venv/bin/python -m app.data.migrate --check "
                f"(README: Commands)")
    return None


def main(argv: list[str] | None = None) -> int:
    try:
        loaded = load_settings()        # every setting, validated before anything starts
    except ConfigurationError as exc:
        print("Cannot start the demo API: the configuration is not valid. Fix these and retry:\n"
              + "\n".join(f"  - {p}" for p in exc.problems), file=sys.stderr)
        return 2
    api = loaded.api
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default=api.host)
    parser.add_argument("--port", type=int, default=api.port)
    args = parser.parse_args(argv)
    problem = database_problem(Path(loaded.data.database_path))
    if problem is not None:
        print(f"Cannot start the demo API: {problem}", file=sys.stderr)
        return 2
    sys.stdout.reconfigure(line_buffering=True)          # status lines appear before uvicorn's log
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    print(f"Marico demo API on http://{args.host}:{args.port}  (turn-based voice; not telephony)")
    print("  SIMULATED mode: available (scripted LLM, STT and TTS; no paid requests)")
    ready = provider_readiness()
    print(f"  LIVE mode: {'ENABLED' if api.live_enabled else 'off (set MARICO_LIVE_MODE=1 to offer it)'}")
    print(f"    language model {loaded.agent.model}: credential "
          f"{ready['anthropic_credential'] or 'NOT FOUND (LIVE calls are refused until one is set)'}")
    print(f"    speech {loaded.voice.stt_model} / {loaded.voice.tts_model}: SARVAM_API_KEY "
          f"{'set' if ready['sarvam_api_key'] else 'NOT SET (LIVE calls are text only)'}")
    print(f"  Console: {'built, served at /' if FRONTEND_DIST.is_dir() else 'run the Vite dev server (frontend/)'}")
    uvicorn.run(create_app(api_settings=dataclasses.replace(api, host=args.host, port=args.port)),
                host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
