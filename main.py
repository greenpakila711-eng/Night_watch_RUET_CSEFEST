"""FastAPI application: /health and /decide."""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from common import HttpError
from config import LOG_LEVEL
from session import SessionManager
from validate import check_accounts, validate_event

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("nightwatch.main")

manager = SessionManager()


app = FastAPI(title="Night Watch")


def _error(status: int, code: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": code})


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


def _reject_constant(value: str) -> None:
    # JSON has no NaN/Infinity; Python's decoder accepts them by default.
    raise ValueError(f"invalid JSON constant {value}")


@app.post("/decide")
async def decide(request: Request) -> JSONResponse:
    try:
        raw_body = await request.body()
        try:
            raw = json.loads(raw_body, parse_constant=_reject_constant)
        except Exception:
            return _error(400, "MALFORMED_JSON")

        if not isinstance(raw, dict):
            return _error(400, "MALFORMED_JSON")

        try:
            event = validate_event(raw)
        except HttpError as exc:
            return _error(exc.status, exc.code)

        try:
            if event["type"] == "SESSION_START":
                session = manager.ensure_started(event)
            else:
                session = manager.get(event["session_id"])
                if session is None:
                    raise HttpError(400, "UNKNOWN_SESSION")
                check_accounts(event, session.accounts)
        except HttpError as exc:
            return _error(exc.status, exc.code)

        try:
            status, body = await session.submit(event)
        except HttpError as exc:
            return _error(exc.status, exc.code)

        return JSONResponse(status_code=status, content=body)
    except Exception as exc:  # noqa: BLE001 - final failure guard
        logger.exception("unhandled request failure: %s", type(exc).__name__)
        return _error(500, "INTERNAL_ERROR")


if __name__ == "__main__":  # pragma: no cover
    import os

    import uvicorn

    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
        workers=1,
    )
