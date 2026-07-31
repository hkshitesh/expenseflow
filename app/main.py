"""FastAPI application entrypoint for ExpenseFlow.

Wires up the app: loads environment variables, creates the database tables on
startup via a lifespan handler, and mounts the expenses router.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from collections.abc import AsyncIterator

from dotenv import load_dotenv
from fastapi import FastAPI, Request, status as http_status
from fastapi.responses import JSONResponse

from app.db import init_db
from app.fx import FXUnavailable
from app.routes import reports_router, router as expenses_router

load_dotenv()


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Create tables before serving; nothing to tear down for the PoC."""
    init_db()
    yield


app = FastAPI(
    title="ExpenseFlow API",
    description="Submit, convert, and approve/reject expenses.",
    version="0.1.0",
    lifespan=lifespan,
)

@app.exception_handler(FXUnavailable)
async def _fx_unavailable_handler(_request: Request, _exc: FXUnavailable) -> JSONResponse:
    """Map an FX lookup failure to 503; the expense was not recorded (§A)."""
    return JSONResponse(
        status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": "FX rate unavailable; expense not recorded"},
    )


app.include_router(expenses_router)
app.include_router(reports_router)
