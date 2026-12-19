"""FastAPI app — one uvicorn worker.

Endpoints:
  POST /api/analyze           multipart form: `file` (PDF/DOCX/TXT) or `text` -> {doc_id, session_id}
                              (+ `prev_doc_id`: a v2 of an analysed v1 -> new doc_id, same session_id)
  GET  /api/stream/{doc_id}   SSE: meta -> board -> hints -> confirm -> numbers -> done
                              (v2: meta -> text_diff -> board -> hints -> confirm -> diff -> numbers -> done)
  GET  /api/negotiate/{doc_id}/{check_id}  SSE: DeepSeek explanation, counter-wording, email (streamed)
  POST /api/preview/{doc_id}/{check_id}    M5c verified fix loop: Rune re-scores the contract with the
                              counter-wording (or {"wording": "..."}) — JSON verdict; recorded previews in replay mode
  GET  /api/redlines/{doc_id} "Proposed Redlines.docx" from the counter-wording generated so far
  GET  /api/samples           [{id, title, display_title, blurb, chars, replay}] — replay: what's recorded
  GET  /api/replay/{id}       SSE: recorded, unmodified events from samples/replays/
  POST /api/whatif           recompute money + what-ifs from verified numbers + slider overrides
  GET  /api/benchmark         eval/results/test_summary.json (generated, never hand-edited),
                              plus "speed_final" and "fixloop" (each file's summary; null when absent)
  GET  /health                {"ok": true, "live": bool, "replay_only": bool, "product", "description"}
Replay mode: no FIREWORKS_API_KEY, REPLAY_ONLY=1, or the user picks a sample (a sample id is
never a live doc_id, so the follow-up endpoints serve its recordings even when a key is set).
In replay mode no endpoint answers with a raw 404/409: anything not recorded gets the
`live_only` envelope ({"available": false, "live_only": true, "message"}) — as JSON, or as
one `live_only` SSE event on the streaming endpoints. Full reference: docs/API.md.
"""
from __future__ import annotations

import asyncio
import json
from datetime import date
from contextlib import aclosing, asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.formparsers import MultiPartParser

from . import checks as checks_mod, config, fixloop, money, negotiate, numbers, redline, replay
from .fw import FwClient, FwUsage
from .ingest import MAX_UPLOAD_BYTES, IngestError, extract_text, make_doc
from .limits import BUDGET, LimitReached, visitor_of
from .pipeline import analyze_stream
from .store import STORE

ROOT = Path(__file__).resolve().parent.parent
SAMPLES_DIR = ROOT / "samples"
REPLAYS_DIR = SAMPLES_DIR / "replays"

# ---- one warm connection to Fireworks (M8, revised in M8.1) ---------------------------
# Every review, counter-wording and preview used to open a new FwClient and pay a
# fresh TLS handshake (~0.3 s per cold start, measured from Lagos). One client now
# lives for the life of the app, and a small keep-warm loop holds the connection
# open so the first model call doesn't pay the handshake. Replay mode never builds
# a client at all.
KEEPALIVE_EXPIRY_S = 180.0       # measured: the connection was still reused after 180 s idle
KEEP_WARM_EVERY_S = 90.0         # HEAD often enough that it never goes 180 s idle
KEEP_WARM = True                 # tests set this False (no network)

_fw_client: FwClient | None = None
_keep_warm_task: asyncio.Task | None = None


def _shared_fw() -> FwClient:
    """The app's one FwClient, created lazily on the first LIVE use (replay mode
    never calls this). Callers never close it: the keep-warm loop and shutdown own it."""
    global _fw_client
    if _fw_client is None:
        _fw_client = FwClient(keepalive_expiry=KEEPALIVE_EXPIRY_S)
    return _fw_client


async def _warm_fw() -> None:
    """One free request (HEAD, no model, no tokens) to keep the connection open.
    Never raises: a lost network must not take anything down with it."""
    try:
        await _shared_fw().warm()
    except Exception:  # noqa: BLE001 - a failed warm-up is harmless by design
        pass


async def _keep_warm_loop() -> None:
    while True:
        STORE.sweep()       # expired contracts leave memory on time, even when nobody is using the site
        await _warm_fw()
        await asyncio.sleep(KEEP_WARM_EVERY_S)


async def _close_shared_fw() -> None:
    global _fw_client
    fw, _fw_client = _fw_client, None
    if fw is not None:
        try:
            await fw.aclose()
        except Exception:  # noqa: BLE001 - shutdown never raises
            pass


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    global _keep_warm_task
    try:
        if KEEP_WARM and config.has_live_key():
            _keep_warm_task = asyncio.create_task(_keep_warm_loop())
        yield
    finally:
        if _keep_warm_task is not None:
            _keep_warm_task.cancel()
            try:
                await _keep_warm_task
            except asyncio.CancelledError:
                pass
            _keep_warm_task = None
        await _close_shared_fw()        # close the shared Fireworks client on shutdown


app = FastAPI(title=f"{config.PRODUCT_NAME}: {config.PRODUCT_DESCRIPTION}", lifespan=_lifespan,
              docs_url="/api/docs", redoc_url=None)  # /docs is the product's own docs page (static/docs)

# ---- request size ---------------------------------------------------------------------
# The whole body is refused up front when it's too big, and one that's small enough stays
# in memory: the form parser's default is to spill files over 1 MB to a temp file on disk.
MAX_BODY_BYTES = MAX_UPLOAD_BYTES + 1024 * 1024       # the file plus the form around it
MultiPartParser.spool_max_size = MAX_BODY_BYTES
_parsing = asyncio.Semaphore(2)                       # PDFs and DOCX files read at once


class BodyLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] in ("POST", "PUT", "PATCH"):
            length = dict(scope["headers"]).get(b"content-length", b"")
            if not length.isdigit():
                return await JSONResponse({"detail": "the request must say how long it is"}, 411)(scope, receive, send)
            if int(length) > MAX_BODY_BYTES:
                return await JSONResponse({"detail": "upload too large (max 10 MB)"}, 413)(scope, receive, send)
        await self.app(scope, receive, send)


app.add_middleware(BodyLimit)


def _visitor(request: Request) -> str:
    return visitor_of(request.client.host if request.client else None,
                      request.headers.getlist("x-forwarded-for"))


SSE_HEADERS = {
    "Content-Type": "text/event-stream",
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
}


@app.get("/health")
async def health() -> JSONResponse:
    return JSONResponse({"ok": True, "live": config.has_live_key(), "replay_only": config.replay_only(),
                         "product": config.PRODUCT_NAME, "description": config.PRODUCT_DESCRIPTION})


async def _ingest_upload(upload: UploadFile) -> dict:
    # bounded read: never buffer more than the cap + 1 byte (review #10)
    data = await upload.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="upload too large (max 10 MB)")
    try:
        async with _parsing:        # in a thread: a slow PDF must not stop the site for everyone else
            text, warnings = await asyncio.to_thread(extract_text, upload.filename or "", data)
    except IngestError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    doc = make_doc(text, upload.filename)
    doc["warnings"] = warnings
    return doc


@app.post("/api/analyze")
async def analyze(request: Request, file: UploadFile | None = File(default=None), text: str | None = Form(default=None),
                  prev_doc_id: str | None = Form(default=None)):
    if not config.has_live_key():
        return JSONResponse(_live_only(replay.ANALYZE_LIVE_ONLY, samples=sorted(replay.sample_ids())))
    try:
        BUDGET.check(_visitor(request))        # say no here, before the visitor waits for a review
    except LimitReached as e:
        raise HTTPException(status_code=429, detail=str(e)) from None
    prev = None
    if prev_doc_id:
        prev = STORE.get(prev_doc_id)
        if prev is None and prev_doc_id in replay.replay_ids():
            # a recorded sample id, not a live doc (review M5d #4)
            raise HTTPException(status_code=409,
                                detail="Recorded samples can't be diffed against a live upload: "
                                       "analyze the contract live first, or open its recorded v2")
        if prev is None:
            raise HTTPException(status_code=404, detail="v1 is unknown or expired: analyze it again first")
        if prev.get("board_rows") is None:
            raise HTTPException(status_code=409, detail="v1 analysis hasn't finished yet")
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
    if prev is not None:
        # M5b: new doc_id (v1 is kept), same session_id (the unchanged prefix stays cached)
        doc["session_id"] = prev["session_id"]
        doc["prev_doc_id"] = prev["doc_id"]
    STORE.put(doc)
    return {"doc_id": doc["doc_id"], "session_id": doc["session_id"], "mode": "live",
            "prev_doc_id": doc.get("prev_doc_id")}


def _live_only(message: str, **extra) -> dict:
    """The one clean answer for anything the recorded replay doesn't cover (never a raw 404/409)."""
    return {"available": False, "live_only": True, "message": message, **extra}


def _sample_ids() -> set[str]:
    return replay.sample_ids()


def _describe(text: str) -> dict:
    """display_title and blurb for a sample, derived from the contract's OWN text
    (the parties and the agreement type), never from the CUAD file name (DESIGN B9-2)."""
    return replay.describe(text)


@app.get("/api/samples")
async def samples():
    """[{id, title, display_title, blurb, chars, replay}] — `replay` says what is recorded
    for the sample (v2 diff id, advice / preview check ids, redlines .docx), from
    samples/replays/manifest.json. display_title / blurb come from the contract text."""
    data = replay.contracts()
    man = (replay.manifest().get("samples") or {})
    out = []
    for samp in data["samples"]:
        path = SAMPLES_DIR / f"{samp['id']}.txt"
        desc = _describe(path.read_text()) if path.exists() else {}
        out.append({"id": samp["id"], "title": samp["title"],
                    "display_title": desc.get("display_title") or samp["title"],
                    "blurb": desc.get("blurb"), "chars": samp["chars"], "replay": man.get(samp["id"])})
    return out


def _replay_mode() -> bool:
    return not config.has_live_key() or config.replay_only()


def _is_replay_request(doc_id: str) -> bool:
    """Replay mode, or a recorded id (sample / v2) that isn't a live doc in the store."""
    return _replay_mode() or (doc_id in replay.replay_ids() and STORE.get(doc_id) is None)


def _sse_live_only(message: str) -> StreamingResponse:
    async def gen():
        yield _sse("live_only", _live_only(message))
    return StreamingResponse(gen(), headers=SSE_HEADERS)


@app.get("/api/stream/{doc_id}")
async def stream(doc_id: str, request: Request):
    if _is_replay_request(doc_id):
        path = _replay_path(doc_id)
        return _replay_stream(path) if path is not None else _sse_live_only(replay.NOT_RECORDED)
    doc = STORE.get(doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="unknown or expired doc: analyze again")
    prev = None
    if doc.get("prev_doc_id"):
        prev = STORE.get(doc["prev_doc_id"])
        if prev is None:
            raise HTTPException(status_code=404, detail="v1 expired: analyze v1 again, then upload v2")

    visitor = _visitor(request)

    async def gen():
        try:
            # the app's one warm connection (M8); closed on shutdown
            with BUDGET.job(visitor, _shared_fw()) as fw:
                # aclosing: on client disconnect the pipeline's finally cancels pending calls (review #14)
                async with aclosing(analyze_stream(fw, doc, prev_doc=prev)) as events:
                    async for ev in events:
                        yield _sse(ev["event"], ev["data"])
        except LimitReached as e:
            yield _sse("error", {"message": str(e)})
        except Exception as e:  # noqa: BLE001 - sanitized, no headers/key inside
            yield _sse("error", {"message": f"{type(e).__name__}: {str(e)[:200]}"})

    return StreamingResponse(gen(), headers=SSE_HEADERS)


def _replay_path(sample_id: str) -> Path | None:
    """Allowlisted sample / v2 ids only, and the path must stay inside REPLAYS_DIR (review #10)."""
    return replay.stream_path(sample_id, REPLAYS_DIR)


@app.get("/api/replay/{sample_id}")
async def replay_stream(sample_id: str):
    path = _replay_path(sample_id)
    if path is None:
        if _replay_mode():
            return _sse_live_only("This isn't one of the recorded samples.")
        raise HTTPException(status_code=404, detail="unknown sample")
    return _replay_stream(path)


def _replay_stream(path: Path) -> StreamingResponse:
    async def gen():
        # real, unmodified recorded events — streamed as-is
        for line in path.read_text().splitlines():
            if line.strip():
                ev = json.loads(line)
                yield _sse(ev["event"], ev["data"])
                await asyncio.sleep(0)

    return StreamingResponse(gen(), headers=SSE_HEADERS)


class PreviewRequest(BaseModel):
    """M5c: optional user-edited wording. Default: the stored counter-wording."""
    wording: str | None = None


class WhatIfRequest(BaseModel):
    """Recompute money + what-ifs for the sliders. `fields` is the `numbers` event's
    fields (live or replay); only entries with status "verified" are used.
    `confirmed_checks` / `ask_lawyer_checks` are the board's CONFIRMED / ASK_A_LAWYER
    check IDs (CONFIRMED wins if a check is in both). Pure arithmetic: no model call."""
    fields: dict = {}
    confirmed_checks: list[str] = []
    ask_lawyer_checks: list[str] = []
    overrides: dict = {}


@app.post("/api/whatif")
async def whatif(req: WhatIfRequest):
    # validate everything BEFORE any arithmetic: bad input is a 400, never a 500 (review #1)
    try:
        overrides = numbers.validate_overrides(req.overrides)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    _, bad = numbers.clean_fields(req.fields)
    if bad:
        raise HTTPException(status_code=400, detail=f"malformed or out-of-range verified field(s): {', '.join(bad)}")
    rows = {cid: {"bucket": "ASK_A_LAWYER"} for cid in req.ask_lawyer_checks}
    rows.update({cid: {"bucket": "CONFIRMED"} for cid in req.confirmed_checks})
    inp = numbers.apply_overrides(numbers.to_inputs(req.fields, rows), overrides)
    try:
        computed = money.compute_all(inp, date.today())
        body = json.dumps({"computed": computed, "overrides": overrides}, allow_nan=False)
    except (OverflowError, ValueError):
        raise HTTPException(status_code=400, detail="these values can't be computed (out of range)") from None
    return Response(body, media_type="application/json")


@app.get("/api/negotiate/{doc_id}/{check_id}")
async def negotiate_stream(doc_id: str, check_id: str, request: Request):
    """SSE: meta -> delta* -> done. DeepSeek Ultra-fast, plain text, for one flagged row.
    Replay: the recorded events for "<sample>/<check>", served unmodified."""
    if _is_replay_request(doc_id):
        evs = replay.negotiate_events(doc_id, check_id)
        if evs is None:
            return _sse_live_only(replay.NOT_RECORDED)

        async def recorded():
            for ev in evs:
                yield _sse(ev["event"], ev["data"])
                await asyncio.sleep(0)
        return StreamingResponse(recorded(), headers=SSE_HEADERS)
    doc = STORE.get(doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="unknown or expired doc: analyze again")
    check = checks_mod.by_id().get(check_id)
    row = (doc.get("board_rows") or {}).get(check_id)
    if check is None or row is None:
        raise HTTPException(status_code=404, detail="unknown check, or the analysis hasn't finished")
    if not negotiate.eligible(row):
        raise HTTPException(status_code=400, detail="only flagged risks (or missing protections) get counter-wording")
    mode, sid, original = negotiate.source_text(row, doc)

    visitor = _visitor(request)

    async def gen():
        usage, timing, buf = FwUsage(), {}, []
        yield _sse("meta", {"check_id": check_id, "model": config.DEEPSEEK_MODEL, "mode": mode, "section": sid})
        try:
            with BUDGET.job(visitor, _shared_fw()) as fw:    # the app's one warm connection (M8)
                async for text in negotiate.stream_advice(fw, check, row, doc, usage=usage, timing=timing):
                    buf.append(text)
                    yield _sse("delta", {"text": text})
        except LimitReached as e:
            yield _sse("error", {"message": str(e)})
            return
        except Exception as e:  # noqa: BLE001 - sanitized
            yield _sse("error", {"message": f"{type(e).__name__}: {str(e)[:200]}"})
            return
        parts = negotiate.parse_parts("".join(buf))
        truncated = timing.get("finish_reason") == "length"   # cut short (review M5b #9)
        doc.setdefault("advice", {})[check_id] = {
            **parts, "mode": mode, "section": sid, "original": original if mode == "amend" else None,
            "truncated": truncated}
        yield _sse("done", {"parts": parts, "timing": timing, "truncated": truncated,
                            "cost_usd": round(usage.cost(config.DEEPSEEK_MODEL), 6)})

    return StreamingResponse(gen(), headers=SSE_HEADERS)


@app.post("/api/preview/{doc_id}/{check_id}")
async def preview(doc_id: str, check_id: str, request: Request, req: PreviewRequest | None = None):
    """M5c verified fix loop: Rune Pass 1 re-scores the contract with the wording
    (the stored counter-wording, or `{"wording": "..."}`) against a fresh score of
    the original. The result is a PREVIEW: "Rune's preview score with this wording.
    Not legal advice, and not re-checked by GLM." It never changes the board.
    In replay mode only recorded previews are served; anything else returns a clean
    live-only message (never a raw 404/409)."""
    wording_raw = req.wording if req is not None else None
    doc = STORE.get(doc_id)
    # replay mode, or a sample's replay (its id is never a live doc_id) even with a key (review M5c #6)
    if _is_replay_request(doc_id):
        rec = fixloop.recorded_preview(f"{doc_id}/{check_id}") if wording_raw is None else None
        if rec is not None:
            return JSONResponse(rec)
        return JSONResponse(_live_only(fixloop.LIVE_ONLY_MESSAGE))
    if doc is None:
        raise HTTPException(status_code=404, detail="unknown or expired doc: analyze again")
    check = checks_mod.by_id().get(check_id)
    if check is None:
        raise HTTPException(status_code=404, detail="unknown check")
    if check.polarity == "info":
        raise HTTPException(status_code=400, detail="info checks have no better or worse direction to preview")
    row = (doc.get("board_rows") or {}).get(check_id)
    if row is None:
        raise HTTPException(status_code=409, detail="the analysis hasn't finished yet")
    from_advice = wording_raw is None
    if from_advice:
        wording_raw = ((doc.get("advice") or {}).get(check_id) or {}).get("counter_wording")
        if not wording_raw:
            raise HTTPException(status_code=409,
                                detail="no counter-wording yet: generate it for this clause first, or send your own wording")
    try:
        wording = fixloop.clean_wording(wording_raw)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    try:
        with BUDGET.job(_visitor(request), _shared_fw()) as fw:    # the app's one warm connection (M8)
            res = await fixloop.preview(fw, doc, check, row, wording)
    except LimitReached as e:
        raise HTTPException(status_code=429, detail=str(e)) from None
    except fixloop.PreviewUnavailable as e:
        raise HTTPException(status_code=502, detail=str(e)) from None
    except Exception as e:  # noqa: BLE001 - sanitized; a preview never 500s
        raise HTTPException(status_code=502, detail=f"preview failed: {type(e).__name__}: {str(e)[:200]}") from None
    cur = (doc.get("advice") or {}).get(check_id)
    if from_advice and cur is not None and cur.get("counter_wording") == wording_raw:
        # remember the preview of the stored wording so the .docx can cite it — only if
        # the advice wasn't regenerated while Rune was scoring (review M5c #7)
        cur["preview"] = {k: res[k] for k in ("verdict", "label", "p_before", "p_after",
                                              "band_before", "band_after", "disclaimer")}
    return JSONResponse(res)


@app.get("/api/redlines/{doc_id}")
async def redlines(doc_id: str, filename: str | None = None):
    """Standalone addendum: one tracked change per flagged clause with counter-wording.
    Replay: the .docx recorded for the sample (built from its recorded advice)."""
    if _is_replay_request(doc_id):
        path = replay.redlines_path(doc_id)
        if path is None:
            return JSONResponse(_live_only(replay.NOT_RECORDED))
        return Response(path.read_bytes(),
                        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        headers={"Content-Disposition": f'attachment; filename="{redline.safe_filename(filename)}"'})
    doc = STORE.get(doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="unknown or expired doc: analyze again")
    entries = redline.entries_from_doc(doc)
    if not entries:
        raise HTTPException(status_code=409, detail="no counter-wording yet: generate it for a flagged clause first")
    name = redline.safe_filename(filename)
    return Response(redline.build_docx(entries),
                    media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


BENCHMARK_SUMMARY = ROOT / "eval" / "results" / "test_summary.json"
SPEED_FINAL = ROOT / "eval" / "results" / "speed_final.json"
FIXLOOP_LIVE = ROOT / "eval" / "results" / "fixloop_live.json"


def _optional_summary(path: Path) -> dict | None:
    """The `summary` object of an eval results file, or None when absent/unreadable."""
    try:
        return json.loads(path.read_text()).get("summary")
    except (OSError, ValueError, AttributeError):
        return None


@app.get("/api/benchmark")
async def benchmark():
    """The generated benchmark summary for the Benchmark tab: eval/results/test_summary.json
    as-is, plus two optional keys (review M5d #1): `speed_final` (the re-measured board
    speed) and `fixloop` (the verified-fix-loop evidence). Every number comes from an eval
    run, none typed by hand."""
    if not BENCHMARK_SUMMARY.exists():
        raise HTTPException(status_code=404, detail="benchmark not generated yet (run eval.run)")
    data = json.loads(BENCHMARK_SUMMARY.read_text())
    data["speed_final"] = _optional_summary(SPEED_FINAL)
    data["fixloop"] = _optional_summary(FIXLOOP_LIVE)
    return JSONResponse(data)


def _sse(event: str, data: dict) -> str:
    # allow_nan=False: NaN/Infinity aren't JSON and would break JSON.parse in the browser (review #2)
    return f"event: {event}\ndata: {json.dumps(data, allow_nan=False)}\n\n"


# Static single-page UI (no build step). Mounted last so /api and /health win.
app.mount("/", StaticFiles(directory=ROOT / "static", html=True), name="static")
