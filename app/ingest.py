"""Ingest: upload guards, text extraction, sectionising, uuid doc IDs.

Extraction works from in-memory BytesIO — no temp files are written at all,
which satisfies "temp files deleted right after extraction" trivially.
"""
from __future__ import annotations

import io
import re
import uuid
import zipfile

# ---- limits ----
MAX_UPLOAD_BYTES = 10 * 1024 * 1024          # 10 MB upload
MAX_DOCX_UNCOMPRESSED = 50 * 1024 * 1024     # 50 MB DOCX zip-bomb guard
MAX_TEXT_CHARS = 250_000                     # hard cap (Rune state cap is 4 MiB anyway)
WARN_TEXT_CHARS = 120_000                    # CUAD was not benchmarked above this
MIN_TEXT_CHARS = 100                         # fewer than this => scanned/image-only PDF
MAX_SECTIONS = 150


class IngestError(ValueError):
    """Clean client error -> HTTP 400 with a safe message."""


def extract_text(filename: str, data: bytes) -> tuple[str, list[str]]:
    """Return (text, warnings) for txt/pdf/docx, with all guards applied.

    Never reads or echoes anything beyond the document's own text.
    """
    warnings: list[str] = []
    if len(data) > MAX_UPLOAD_BYTES:
        raise IngestError("upload too large (max 10 MB)")

    name = (filename or "").lower()
    if name.endswith(".docx") or (not name and data[:2] == b"PK"):
        text = _extract_docx(data)
    elif name.endswith(".pdf") or (not name and data[:5] == b"%PDF-"):
        text = _extract_pdf(data)
    else:
        # plain text / markdown paste-as-file
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise IngestError("unsupported file type: paste the text or upload a text-based PDF/DOCX") from None

    text = text.strip("﻿").strip()
    if len(text) < MIN_TEXT_CHARS:
        raise IngestError(
            "couldn't read enough text: this looks like a scanned or image-only document. "
            "Paste the text or upload a text-based PDF/DOCX."
        )
    if len(text) > MAX_TEXT_CHARS:
        raise IngestError(f"document too long ({len(text):,} characters; max {MAX_TEXT_CHARS:,})")
    if len(text) > WARN_TEXT_CHARS:
        warnings.append(
            f"document is {len(text):,} characters; our benchmark only covers contracts up to {WARN_TEXT_CHARS:,}"
        )
    return text, warnings


def _extract_pdf(data: bytes) -> str:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        pages = [(page.extract_text() or "") for page in reader.pages]
    except Exception as e:  # noqa: BLE001 - any pdf parse failure is a clean 400
        raise IngestError(f"couldn't parse this PDF ({type(e).__name__}): is it text-based?") from None
    return "\n\n".join(pages)


def _extract_docx(data: bytes) -> str:
    # zip-bomb guard BEFORE handing bytes to python-docx
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            total = sum(zi.file_size for zi in z.infolist())
    except zipfile.BadZipFile:
        raise IngestError("couldn't parse this DOCX (not a valid zip)") from None
    if total > MAX_DOCX_UNCOMPRESSED:
        raise IngestError("DOCX too large when decompressed (max 50 MB)")

    import docx

    try:
        d = docx.Document(io.BytesIO(data))
        paras = [p.text for p in d.paragraphs if p.text.strip()]
        # tables too — liability caps hide in tables
        for table in d.tables:
            for row in table.rows:
                for cell in row.cells:
                    if cell.text.strip():
                        paras.append(cell.text)
        return "\n\n".join(paras)
    except Exception as e:  # noqa: BLE001
        raise IngestError(f"couldn't parse this DOCX ({type(e).__name__})") from None


FALLBACK_MIN_CHARS = 4000        # the benchmark's cutoff: changing it re-splits a benchmark contract
UPLOAD_FALLBACK_MIN_CHARS = 600  # uploads: a one-page PDF deserves real sections too
FALLBACK_CHUNK_CHARS = 1500
HEADING_RE = re.compile(r"\n(?=[ \t]*(?:\d{1,2}(?:\.\d{1,2})*\.?\s+\S|Section\s+\d+|SECTION\s+\d+|ARTICLE\s+[IVXLC\d]+|Article\s+[IVXLC\d]+))")


def _split(ctx: str, sep: str) -> list[tuple[int, int]]:
    """Spans between separator matches (separators excluded)."""
    out, pos = [], 0
    for m in re.finditer(sep, ctx):
        if m.start() > pos:
            out.append((pos, m.start()))
        pos = m.end()
    if pos < len(ctx):
        out.append((pos, len(ctx)))
    return out


def _split_before(ctx: str, pattern: re.Pattern) -> list[tuple[int, int]]:
    """Spans starting at each line that matches `pattern` (lookahead split)."""
    cuts = [0] + [m.start() + 1 for m in pattern.finditer(ctx)] + [len(ctx)]
    return [(a, b) for a, b in zip(cuts, cuts[1:]) if b > a and ctx[a:b].strip()]


def _line_chunks(ctx: str, size: int) -> list[tuple[int, int]]:
    """~size-char chunks that end on a line break."""
    out, start = [], 0
    while start < len(ctx):
        end = min(len(ctx), start + size)
        if end < len(ctx):
            nl = ctx.rfind("\n", start + size // 2, end)
            if nl > start:
                end = nl + 1
        out.append((start, end))
        start = end
    return out


def sectionize(ctx: str, max_sections: int = MAX_SECTIONS,
               fallback_min_chars: int = FALLBACK_MIN_CHARS) -> list[tuple[str, int, int, str]]:
    """Split text into <= max_sections chunks on paragraph breaks.

    Ported from smoke-tests/test1_rune_contracts.py. Returns
    [(section_id "S001…", start, end, stripped_text)]. IDs are stable for the
    same text (position-based, deterministic).
    """
    paras = _split(ctx, r"\n\s*\n")
    # Fallback (review #12): many PDFs separate lines with single "\n" only, which
    # would give one giant S001. Split on numbered-heading lines instead, and if
    # that still yields too few pieces, on line-aligned ~1,500-char chunks.
    if len(paras) <= 2 and len(ctx) > fallback_min_chars:
        paras = _split_before(ctx, HEADING_RE)
        if len(paras) <= 2:
            paras = _line_chunks(ctx, FALLBACK_CHUNK_CHARS)

    target = max(500, len(ctx) // max_sections + 1)
    chunks, cur = [], None
    for s, e in paras:
        if cur is None:
            cur = [s, e]
        elif cur[1] - cur[0] < target:
            cur[1] = e
        else:
            chunks.append(cur)
            cur = [s, e]
    if cur:
        chunks.append(cur)

    while len(chunks) > max_sections:  # merge smallest neighbours
        i = min(range(len(chunks) - 1),
                key=lambda k: chunks[k][1] - chunks[k][0] + chunks[k + 1][1] - chunks[k + 1][0])
        chunks[i] = [chunks[i][0], chunks[i + 1][1]]
        del chunks[i + 1]

    return [(f"S{i + 1:03d}", s, e, ctx[s:e].strip()) for i, (s, e) in enumerate(chunks)]


def make_doc(text: str, filename: str | None = None) -> dict:
    """Build a doc record. doc_id/session_id are uuid4 — never derived from
    filename or title (which can contain client names)."""
    secs = sectionize(text, fallback_min_chars=UPLOAD_FALLBACK_MIN_CHARS)
    return {
        "doc_id": str(uuid.uuid4()),
        "session_id": str(uuid.uuid4()),
        "text": text,
        "sections": secs,  # [(sid, start, end, text)]
        "warnings": [] if len(text) <= WARN_TEXT_CHARS else [
            f"document is {len(text):,} characters; our benchmark only covers up to {WARN_TEXT_CHARS:,}"
        ],
        "filename_kind": _kind(filename),
    }


def _kind(filename: str | None) -> str:
    name = (filename or "").lower()
    if name.endswith(".pdf"):
        return "pdf"
    if name.endswith(".docx"):
        return "docx"
    return "text"


def rune_state(doc: dict) -> dict:
    """Rune `state`: contract text ONLY here, never in question strings."""
    return {"contract_sections": [{"id": sid, "text": t} for sid, _, _, t in doc["sections"]]}


def labeled_text(doc: dict) -> str:
    """Contract text with section labels, e.g. "[S001] ...". This EXACT string is the
    shared cached prefix for the GLM calls in M2 (verify) and M5a (numbers) — build it
    only here so both prompts start byte-identically."""
    return "\n\n".join(f"[{sid}] {t}" for sid, _, _, t in doc["sections"])
