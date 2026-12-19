"""M1 unit tests: sectioniser, batching, bisect, ingest guards, store."""
from __future__ import annotations

import json
import re

import pytest

from app import rune
from app.fw import FwRetryable400, FwUsage
from app.ingest import (
    IngestError, MAX_TEXT_CHARS, WARN_TEXT_CHARS, extract_text, make_doc,
    sectionize,
)
from app.store import DocStore


# ---------- sectioniser ----------

def test_sectionise_small_text_one_section():
    text = "One paragraph only, no double breaks to split on. " * 5
    secs = sectionize(text)
    assert len(secs) == 1
    assert secs[0][0] == "S001"
    assert secs[0][3] == text.strip()


def test_sectionise_caps_at_150_and_stable_ids():
    # many paragraphs forces merging down to <= 150
    text = "\n\n".join(f"Paragraph {i} " + "x" * 200 for i in range(600))
    secs = sectionize(text)
    assert len(secs) <= 150
    ids = [s[0] for s in secs]
    assert ids == [f"S{i+1:03d}" for i in range(len(secs))]
    # stable: same input -> same ids
    assert [s[0] for s in sectionize(text)] == ids


def test_sectionise_covers_whole_text():
    text = "\n\n".join("para " + str(i) + " " + "y" * 80 for i in range(40))
    secs = sectionize(text)
    # sections tile the text except for the "\n\n" separators they split on
    assert secs[0][1] == 0
    assert secs[-1][2] == len(text)
    for (_, s1, e1, _), (_, s2, _, _) in zip(secs, secs[1:]):
        assert 0 <= s2 - e1 <= 2  # only the paragraph separator lies between
    assert "".join(text[s:e] for _, s, e, _ in secs).replace("\n", "") == text.replace("\n", "")


def test_sectionise_ids_position_based():
    a = sectionize("hello\n\nworld")
    b = sectionize("hello\n\nworld")
    assert a == b


# ---------- batching ----------

def test_batch_no_batch_over_budget():
    qs = {f"p{i}": {"type": "noul", "instructions": "x" * 900} for i in range(40)}
    batches = rune.batch_questions(qs)
    assert batches
    for b in batches:
        assert rune.estimate_tokens(b) <= rune.Q_TOKEN_BUDGET + 0.001 or len(b) == 1
        assert len(b) <= rune.MAX_QUESTIONS_PER_REQUEST
    assert sum(len(b) for b in batches) == 40


def test_batch_single_oversized_question_alone():
    big = {"type": "choice", "instructions": "y" * 90_000}
    batches = rune.batch_questions({"a": big, "b": {"type": "noul", "instructions": "small"}})
    assert len(batches) == 2
    assert list(batches[0])[0] in ("a", "b")  # order preserved, big one isolated
    assert any("a" in b and len(b) == 1 for b in batches)


def test_batch_questions_cap():
    qs = {f"p{i}": {"type": "noul", "instructions": "tiny"} for i in range(600)}
    for b in rune.batch_questions(qs):
        assert len(b) <= rune.MAX_QUESTIONS_PER_REQUEST


# ---------- bisect-on-400 (mocked) ----------

class MockClient:
    """Fails the FIRST whole batch with a packed-branch 400, then succeeds per half."""
    def __init__(self):
        self.calls: list[dict] = []

    async def post(self, path, payload, headers=None, usage=None, retries=4):
        self.calls.append(payload)
        qids = list(payload["questions"])
        if len(qids) > 2:
            raise FwRetryable400("packed branch span 17000 exceeds limit 16384")
        usage.requests += 1
        return {"answers": {q: {"noul": 0.42} for q in qids}}


import asyncio


def test_bisect_splits_and_succeeds():
    qs = {f"p{i}": {"type": "noul", "instructions": "q" * 300} for i in range(8)}
    state = {"contract_sections": [{"id": "S001", "text": "t"}]}
    out, usage = {}, FwUsage()
    asyncio.run(rune._send_with_bisect(MockClient(), state, qs, {}, usage, out))
    assert len(out) == 8
    assert all(v == {"noul": 0.42} for v in out.values())


class FailOnceHalfClient:
    """First call (8 questions) fails; halves of 4 also fail; 2s succeed."""
    def __init__(self):
        self.calls = 0

    async def post(self, path, payload, headers=None, usage=None, retries=4):
        self.calls += 1
        qids = list(payload["questions"])
        if len(qids) > 2:
            raise FwRetryable400("packed branch span exceeds limit 16384")
        usage.requests += 1
        return {"answers": {q: {"noul": 0.1} for q in qids}}


def test_bisect_recurses():
    qs = {f"p{i}": {"type": "noul", "instructions": "q" * 300} for i in range(8)}
    state = {"contract_sections": [{"id": "S001", "text": "t"}]}
    out, usage = {}, FwUsage()
    asyncio.run(rune._send_with_bisect(FailOnceHalfClient(), state, qs, {}, usage, out))
    assert len(out) == 8


# ---------- ingest guards ----------

def test_upload_size_guard():
    with pytest.raises(IngestError, match="10 MB"):
        extract_text("a.pdf", b"x" * (10 * 1024 * 1024 + 1))


def test_text_too_short_scanned_pdf():
    # a VALID pdf whose page has no extractable text (image-only) -> "scanned" 400
    from pypdf import PdfWriter

    w = PdfWriter()
    w.add_blank_page(width=612, height=792)
    import io as _io
    buf = _io.BytesIO()
    w.write(buf)
    with pytest.raises(IngestError, match="scanned"):
        extract_text("scan.pdf", buf.getvalue())


def test_corrupt_pdf_clean_400():
    with pytest.raises(IngestError):
        extract_text("broken.pdf", b"%PDF-1.4 not a real pdf")


def test_text_over_hard_cap():
    with pytest.raises(IngestError, match="too long"):
        extract_text("a.txt", ("word " * (MAX_TEXT_CHARS // 5 + 1)).encode())


def test_text_warning_above_120k():
    text = "word " * (WARN_TEXT_CHARS // 5 + 1)
    assert len(text) < MAX_TEXT_CHARS
    out, warnings = extract_text("a.txt", text.encode())
    assert len(out) > WARN_TEXT_CHARS
    assert warnings and "benchmark" in warnings[0]


def test_docx_zip_bomb_guard():
    import io as _io
    import zipfile
    buf = _io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", "z" * (51 * 1024 * 1024))
    with pytest.raises(IngestError, match="50 MB"):
        extract_text("a.docx", buf.getvalue())


def test_make_doc_uuid_ids_not_from_filename():
    doc = make_doc("some real contract text here. " * 20, filename="Acme Corp MSA 2026.docx")
    assert doc["doc_id"] != doc["session_id"]
    assert len(doc["doc_id"]) == 36
    assert "acme" not in doc["doc_id"].lower()
    assert doc["sections"][0][0] == "S001"


def test_plain_text_roundtrip():
    text = "This is a plain contract body. " * 20
    out, warnings = extract_text(None, text.encode())
    assert out.startswith("This is a plain")
    assert warnings == []


# ---------- store ----------

def test_store_ttl_and_cap():
    s = DocStore(max_docs=3, ttl_s=0.05)
    for i in range(5):
        s.put({"doc_id": f"d{i}", "session_id": "s", "text": "t", "sections": []})
    assert len(s) == 3  # capped
    assert s.get("d4") is not None
    import time
    time.sleep(0.06)
    assert s.get("d4") is None  # expired


def test_a_one_page_pdf_gets_real_sections_but_the_benchmark_split_is_unchanged():
    # PDF text: one line break between clauses, no blank lines
    body = "SERVICES AGREEMENT\n" + "\n".join(
        f"{i}. Clause {i}. " + "The contractor will do the work described here. " * 6 for i in range(1, 9))
    assert 600 < len(body) < 4000
    secs = make_doc(body)["sections"]
    assert len(secs) >= 3
    assert all(re.match(r"\d\. Clause", s[3]) for s in secs[1:])        # each starts at a clause heading
    assert "".join(s[3] for s in secs).replace("\n", "").replace(" ", "") == body.replace("\n", "").replace(" ", "")
    assert len(sectionize(body)) == 1                                   # what eval/ calls
