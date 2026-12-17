"""FastAPI app — single uvicorn worker (in-memory doc store)."""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import config

app = FastAPI(title="Contract Stress-Tester")


@app.get("/health")
async def health() -> JSONResponse:
    return JSONResponse({"ok": True, "live": config.has_live_key()})


# Static single-page UI (no build step). Mounted last so /api and /health win.
app.mount("/", StaticFiles(directory="static", html=True), name="static")
