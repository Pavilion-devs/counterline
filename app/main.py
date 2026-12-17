"""FastAPI app — one uvicorn worker.

Endpoints:
  POST /api/analyze           multipart form: `file` (PDF/DOCX/TXT) or `text` -> {doc_id, session_id}
  GET  /api/stream/{doc_id}   SSE: meta -> board -> hints -> confirm -> done
  GET  /api/samples           [{id, title, chars}] from samples/contracts.json
  GET  /api/replay/{id}       SSE: recorded, unmodified events from samples/replays/
  POST /api/whatif           recompute money + what-ifs from verified numbers + slider overrides
  GET  /api/benchmark         eval/results/test_summary.json (generated, never hand-edited)
  GET  /health                {"ok": true, "live": bool, "replay_only": bool}
Replay mode: no FIREWORKS_API_KEY, REPLAY_ONLY=1, or the user picks a sample.
"""
from __future__ import annotations

import asyncio
import json
from datetime import date
from contextlib import aclosing
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import config, money, numbers
from .fw import FwClient
from .ingest import MAX_UPLOAD_BYTES, IngestError, extract_text, make_doc
from .pipeline import analyze_stream
from .store import STORE

ROOT = Path(__file__).resolve().parent.parent
SAMPLES_DIR = ROOT / "samples"
REPLAYS_DIR = SAMPLES_DIR / "replays"

app = FastAPI(title="Contract Stress-Tester")

SSE_HEADERS = {
    "Content-Type": "text/event-stream",
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
}


@app.get("/health")
async def health() -> JSONResponse:
    return JSONResponse({"ok": True, "live": config.has_live_key(), "replay_only": config.replay_only()})


async def _ingest_upload(upload: UploadFile) -> dict:
    # bounded read: never buffer more than the cap + 1 byte (review #10)
    data = await upload.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="upload too large (max 10 MB)")
    try:
        text, warnings = extract_text(upload.filename or "", data)
    except IngestError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    doc = make_doc(text, upload.filename)
    doc["warnings"] = warnings
    return doc


@app.post("/api/analyze")
async def analyze(file: UploadFile | None = File(default=None), text: str | None = Form(default=None)):
    if not config.has_live_key():
        raise HTTPException(status_code=409, detail="no FIREWORKS_API_KEY configured — use replay mode (the sample buttons)")
    if file is not None and file.filename:
        doc = await _ingest_upload(file)
    elif text and text.strip():
        # same guards as files (length cap, too-short, 120K warning)
        try:
            clean, warnings = extract_text("pasted.txt", text.encode("utf-8"))
        except IngestError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None
        doc = make_doc(clean)
        doc["warnings"] = warnings
    else:
        raise HTTPException(status_code=400, detail="upload a file or paste contract text")
    STORE.put(doc)
    return {"doc_id": doc["doc_id"], "session_id": doc["session_id"], "mode": "live"}


def _sample_ids() -> set[str]:
    data = json.loads((SAMPLES_DIR / "contracts.json").read_text())
    return {s["id"] for s in data["samples"]}


@app.get("/api/samples")
async def samples():
    data = json.loads((SAMPLES_DIR / "contracts.json").read_text())
    return [{"id": s["id"], "title": s["title"], "chars": s["chars"]} for s in data["samples"]]


@app.get("/api/stream/{doc_id}")
async def stream(doc_id: str):
    doc = STORE.get(doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="unknown or expired doc — analyze again")
    if not config.has_live_key():
        raise HTTPException(status_code=409, detail="no FIREWORKS_API_KEY configured — use replay mode")

    async def gen():
        async with FwClient() as fw:
            # aclosing: on client disconnect the pipeline's finally cancels pending calls (review #14)
            async with aclosing(analyze_stream(fw, doc)) as events:
                try:
                    async for ev in events:
                        yield _sse(ev["event"], ev["data"])
                except Exception as e:  # noqa: BLE001 - sanitized, no headers/key inside
                    yield _sse("error", {"message": f"{type(e).__name__}: {str(e)[:200]}"})

    return StreamingResponse(gen(), headers=SSE_HEADERS)


def _replay_path(sample_id: str) -> Path | None:
    """Allowlisted sample ids only, and the path must stay inside REPLAYS_DIR (review #10)."""
    if sample_id not in _sample_ids():
        return None
    path = (REPLAYS_DIR / f"{sample_id}.jsonl").resolve()
    if path.parent != REPLAYS_DIR.resolve() or not path.exists():
        return None
    return path


@app.get("/api/replay/{sample_id}")
async def replay(sample_id: str):
    path = _replay_path(sample_id)
    if path is None:
        raise HTTPException(status_code=404, detail="unknown sample")

    async def gen():
        # real, unmodified recorded events — streamed as-is
        for line in path.read_text().splitlines():
            if line.strip():
                ev = json.loads(line)
                yield _sse(ev["event"], ev["data"])
                await asyncio.sleep(0)

    return StreamingResponse(gen(), headers=SSE_HEADERS)


class WhatIfRequest(BaseModel):
    """Recompute money + what-ifs for the sliders. `fields` is the `numbers` event's
    fields (live or replay); only entries with status "verified" are used. `flags`
    are the board's CONFIRMED checks. Pure arithmetic: no model call."""
    fields: dict = {}
    confirmed_checks: list[str] = []
    overrides: dict = {}


@app.post("/api/whatif")
async def whatif(req: WhatIfRequest):
    rows = {cid: {"bucket": "CONFIRMED"} for cid in req.confirmed_checks}
    inp = numbers.apply_overrides(numbers.to_inputs(req.fields, rows), {
        k: v for k, v in req.overrides.items() if k in ("total_value", "duration_months")})
    for k in ("total_value", "duration_months"):
        v = req.overrides.get(k)
        if v is not None and not (isinstance(v, (int, float)) and 0 < v < 1e10):
            raise HTTPException(status_code=400, detail=f"{k} must be a positive number")
    return JSONResponse({"computed": money.compute_all(inp, date.today()),
                         "overrides": {k: v for k, v in req.overrides.items() if k in ("total_value", "duration_months")}})


BENCHMARK_SUMMARY = ROOT / "eval" / "results" / "test_summary.json"


@app.get("/api/benchmark")
async def benchmark():
    """The generated benchmark summary (eval/results/test_summary.json) for the Benchmark tab.
    Served as-is: every number comes from the eval run, none typed by hand."""
    if not BENCHMARK_SUMMARY.exists():
        raise HTTPException(status_code=404, detail="benchmark not generated yet (run eval.run)")
    return JSONResponse(json.loads(BENCHMARK_SUMMARY.read_text()))


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


# Static single-page UI (no build step). Mounted last so /api and /health win.
app.mount("/", StaticFiles(directory=ROOT / "static", html=True), name="static")
