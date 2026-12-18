"""M5b.1 fix pass: one test per repro in the M5b + M5a.1 review:
Must #1-#5, Should #6, #7, #9, #10, #11, Nice #12, #13, #14, #15. All offline."""
from __future__ import annotations

import asyncio
import io
import json
import re
import threading
import zipfile
from datetime import date
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import checks as checks_mod, diff, fw as fwmod, money, negotiate, numbers, redline
from app.bucket import ASK_A_LAWYER, CONFIRMED, Thresholds
from app.fw import FwClient, FwError, FwUsage
from app.ingest import make_doc
from app.money import Inputs
from app.pipeline import analyze, analyze_stream, numbers_changes
from app.verify import APPROX, CORRECTED, check_quote
from tests.test_e0 import FakeFw, _probs

ROOT = Path(__file__).resolve().parent.parent
TH = Thresholds(0.15, 0.3, 0.5, 0.7)
TODAY = date(2026, 12, 18)


@pytest.fixture(autouse=True)
def fixed_thresholds(monkeypatch):
    from app import thresholds
    monkeypatch.setattr(thresholds, "thresholds_for", lambda cid: TH)


def _c(cid):
    return checks_mod.get(cid)


def _sections(*texts):
    return [(f"S{i + 1:03d}", 0, 0, t) for i, t in enumerate(texts)]


# ================================================================ #1 approx is never verbatim

def test_1_fuzzy_wrong_section_quote_is_approx_never_corrected():
    secs = _sections(
        "1. PAYMENT. Client shall pay each invoice within ninety (90) days of receipt.",
        "2. LIABILITY. The total liability of either party shall not exceed the fees paid hereunder.")
    typo = "The total liabil1ty of either party shall not exceed the fees paid hereunder."   # 1-char typo in the QUOTE
    qc = check_quote(typo, "S001", secs)
    assert qc.status == APPROX and qc.approx is True and qc.true_section == "S002"
    exact = check_quote("The total liability of either party shall not exceed the fees paid hereunder.", "S001", secs)
    assert exact.status == CORRECTED and exact.approx is False       # exact match elsewhere: still corrected


def test_1_approx_quote_in_another_section_is_never_amended_or_struck():
    secs = _sections(
        "1. PAYMENT. Client shall pay each invoice within ninety (90) days of receipt.",
        "2. LIABILITY. The total liability of either party shall not exceed the fees paid hereunder.")
    doc = {"sections": secs}
    # what the pipeline now stores for that quote: approx + true_section, flagged quote_approx
    row = {"quote": "The total liabil1ty of either party shall not exceed the fees paid hereunder.",
           "quote_status": APPROX, "quote_approx": True, "true_section": "S002", "hint": []}
    mode, sid, text = negotiate.source_text(row, doc)
    assert mode == "add" and sid is None and "liabil1ty" not in text
    # even a legacy row that says "corrected" can't be amended once quote_approx is set
    legacy = {**row, "quote_status": "corrected"}
    assert negotiate.source_text(legacy, doc)[0] == "add"


def test_1_pipeline_stores_quote_approx():
    doc = make_doc("1. PAYMENT. Client shall pay each invoice within ninety (90) days of receipt.\n\n"
                   "2. LIABILITY. The total liability of either party shall not exceed the fees paid hereunder.\n\n"
                   "3. LAW. Governed by the laws of the State of Delaware.")
    typo = "The total liabil1ty of either party shall not exceed the fees paid hereunder."
    fw = FakeFw(_probs(CUAD_UNCAPPED_LIABILITY=0.95),
                [{"CUAD_UNCAPPED_LIABILITY": {"present": True, "section": "S001", "quote": typo, "explanation": "x"}}])
    r = asyncio.run(analyze(fw, doc, with_numbers=False))
    row = r["checks"]["CUAD_UNCAPPED_LIABILITY"]
    assert row["quote_status"] == APPROX and row["quote_approx"] is True
    assert row["true_section"] in ("S001", "S002")   # where the fuzzy window landed


# ================================================================ #2 clause edited -> rerun System 2

def test_2_verbatim_quote_in_an_edited_clause_is_not_reused():
    v1 = {"sections": _sections("1. LIABILITY. Provider is liable for all direct and indirect damages.",
                                "2. TERM. One year.")}
    v2 = {"sections": _sections("1. LIABILITY. Provider is liable for all direct and indirect damages, "
                                "provided total liability shall not exceed $5,000.", "2. TERM. One year.")}
    td = diff.text_diff(v1, v2)
    quote = "Provider is liable for all direct and indirect damages."
    v1_rows = {"CUAD_UNCAPPED_LIABILITY": {"p": 0.5, "present": True, "quote": quote, "true_section": "S001"}}
    rerun, reused, why, _ = diff.plan_system2([_c("CUAD_UNCAPPED_LIABILITY")], {"CUAD_UNCAPPED_LIABILITY": 0.45},
                                              v1_rows, v2["sections"], lambda cid: TH, 0.162, td)
    assert [c.id for c in rerun] == ["CUAD_UNCAPPED_LIABILITY"] and not reused
    assert why["CUAD_UNCAPPED_LIABILITY"] == "clause_edited"


def test_2_edit_in_another_section_still_reuses():
    v1 = {"sections": _sections("1. LIABILITY. Provider is liable for all direct and indirect damages.",
                                "2. TERM. One year.")}
    v2 = {"sections": _sections("1. LIABILITY. Provider is liable for all direct and indirect damages.",
                                "2. TERM. Two years.")}
    td = diff.text_diff(v1, v2)
    v1_rows = {"CUAD_UNCAPPED_LIABILITY": {"p": 0.5, "present": True,
                                           "quote": "Provider is liable for all direct and indirect damages.",
                                           "true_section": "S001"}}
    rerun, reused, why, _ = diff.plan_system2([_c("CUAD_UNCAPPED_LIABILITY")], {"CUAD_UNCAPPED_LIABILITY": 0.45},
                                              v1_rows, v2["sections"], lambda cid: TH, 0.162, td)
    assert not rerun and why["CUAD_UNCAPPED_LIABILITY"] == "reused:quote_unchanged"


def test_2_absent_verdict_reruns_when_the_hinted_section_was_edited():
    v1 = {"sections": _sections("1. LIABILITY. Provider is liable for all damages.", "2. TERM. One year.")}
    v2 = {"sections": _sections("1. LIABILITY. Provider is liable for all damages. No non-compete applies.",
                                "2. TERM. One year.")}
    td = diff.text_diff(v1, v2)
    row = {"p": 0.4, "present": False, "hint": ["S001"]}
    rerun, _, why, _ = diff.plan_system2([_c("CUAD_NON_COMPETE")], {"CUAD_NON_COMPETE": 0.42},
                                         {"CUAD_NON_COMPETE": row}, v2["sections"], lambda cid: TH, 0.162, td)
    assert [c.id for c in rerun] == ["CUAD_NON_COMPETE"] and why["CUAD_NON_COMPETE"] == "clause_edited"
    row2 = {**row, "hint": ["S002"]}                      # hint elsewhere, S002 unchanged -> reuse
    rerun2, reused2, why2, _ = diff.plan_system2([_c("CUAD_NON_COMPETE")], {"CUAD_NON_COMPETE": 0.42},
                                                 {"CUAD_NON_COMPETE": row2}, v2["sections"], lambda cid: TH, 0.162, td)
    assert not rerun2 and why2["CUAD_NON_COMPETE"] == "reused:absent_and_stable" and reused2


# ================================================================ #3 v2 numbers failure is not a deletion

M5A_REPLY = {
    "fee": {"amount": 6000, "period": "month", "quote": "Client shall pay a monthly fee of $6,000.", "section": "S001"},
    "payment_days": None, "liability_cap": None, "notice_days": None,
    "renewal_term_months": None, "initial_term_months": None, "start_date": None,
}


def _numbers_doc():
    return make_doc("1. FEES. Client shall pay a monthly fee of $6,000.\n\n"
                    "2. TERM. This Agreement continues for twelve (12) months.\n\n"
                    "3. LAW. Governed by the laws of the State of Delaware.")


def test_3_v2_numbers_extraction_failure_does_not_report_deleted_numbers():
    v1 = _numbers_doc()
    fw1 = FakeFw(_probs(CUAD_GOVERNING_LAW=0.95), [{"CUAD_GOVERNING_LAW": {"present": False}}, M5A_REPLY])
    r1 = asyncio.run(analyze(fw1, v1, with_numbers=True))
    assert r1["numbers"]["status"] == "ok" and r1["numbers"]["fields"]["fee"]["status"] == "verified"

    v2 = _numbers_doc()
    v2["session_id"] = v1["session_id"]
    # v2 reuses v1's absent verdict (same text, stable p), so the next GLM call is numbers
    fw2 = FakeFw(_probs(CUAD_GOVERNING_LAW=0.95), ["not json", "still not json"])
    r2 = asyncio.run(analyze(fw2, v2, with_numbers=True, prev_doc=v1))
    assert r2["numbers"]["status"] == "extraction_failed"
    assert r2["numbers"]["changed_vs_v1"] is None
    assert r2["numbers"]["changed_vs_v1_skipped"] == "v2_numbers_not_ok"


def test_3_both_ok_diffs_and_flags_extraction_variance():
    v1 = _numbers_doc()
    fw1 = FakeFw(_probs(CUAD_GOVERNING_LAW=0.95), [{"CUAD_GOVERNING_LAW": {"present": False}}, M5A_REPLY])
    asyncio.run(analyze(fw1, v1, with_numbers=True))
    v2 = _numbers_doc()
    v2["session_id"] = v1["session_id"]
    # same text, but v2's extraction returns a quote that doesn't verify (model variance)
    dropped = {**M5A_REPLY, "fee": {**M5A_REPLY["fee"], "quote": "Client shall pay a monthly fee of $9,999."}}
    fw2 = FakeFw(_probs(CUAD_GOVERNING_LAW=0.95), [dropped])
    r2 = asyncio.run(analyze(fw2, v2, with_numbers=True, prev_doc=v1))
    ch = r2["numbers"]["changed_vs_v1"]
    assert ch["fee"]["v1"] == 6000 and ch["fee"]["v2"] is None
    assert ch["fee"]["edit_touched_clause"] is False      # identical text: extraction variance


# ================================================================ #4 renewal bulk-jump never overshoots

@pytest.mark.parametrize("start", [date(1900, 1, 1), date(1950, 1, 1), date(1970, 1, 1), date(1975, 1, 1)])
def test_4_bulk_jump_never_skips_the_next_deadline(start):
    inp = Inputs(start_date=start, duration_months=1, renewal_term_months=1, notice_days=15, auto_renew=True)
    r = money.renewal_line(inp, TODAY)
    assert r["available"] and r["deadline"] == "2027-01-17" and r["days_left"] == 30


def test_4_fractional_term_lands_within_one_term_of_today():
    inp = Inputs(start_date=date(1900, 1, 1), duration_months=1, renewal_term_months=0.017,
                 notice_days=1, auto_renew=True)
    r = money.renewal_line(inp, TODAY)
    assert r["available"] and 0 <= r["days_left"] < 30          # was 666 days (2028-10-14)


# ================================================================ #5 prefixed dollars + cap kind

@pytest.mark.parametrize("quote", [
    "The fee payable is CAD $5,000 in total.",
    "The fee payable is C$5,000 in total.",
    "The fee payable is AUD $5,000 in total.",
    "The fee is S$5,000 total.",
])
def test_5_prefixed_dollar_fee_is_non_usd_never_verified(quote):
    assert numbers.non_usd_in_quote(quote) and not numbers.money_in_quote(5000, quote)
    doc = make_doc("1. FEES. " + quote + "\n\n2. OTHER. Something else entirely that is long enough here.")
    f = numbers.verify_fields({"fee": {"amount": 5000, "period": "total", "section": "S001", "quote": quote}}, doc)["fee"]
    assert f["status"] == "dropped" and f["reason"] == "non_usd_currency"


def test_5_plain_and_us_dollars_still_verify():
    for q in ("The fee is a $5,000 retainer.", "The fee is US$5,000 total.", "The fee is $5,000 total."):
        assert not numbers.non_usd_in_quote(q) and numbers.money_in_quote(5000, q)


def test_5_fees_months_cap_survives_a_euro_minimum_in_the_same_quote():
    q = "Aggregate liability shall not exceed the fees paid in the prior 12 months (minimum €1,000)."
    doc = make_doc("1. LIABILITY. " + q + "\n\n2. OTHER. Something else entirely that is long enough here.")
    f = numbers.verify_fields({"liability_cap": {"kind": "fees_months", "value": 12, "section": "S001",
                                                 "quote": q}}, doc)["liability_cap"]
    assert f["status"] == "verified" and f["value"] == 12


# ================================================================ #6 off the loop + no double scan

class RecordingFw(FakeFw):
    def __init__(self, probs, script):
        super().__init__(probs, script)
        self.glm_prompts = []

    async def post(self, path, payload, headers=None, retries=4, usage=None):
        if path == "/chat/completions":
            self.glm_prompts.append(payload["messages"][0]["content"])
        return await super().post(path, payload, headers, retries, usage)


def _tickets():
    return (make_doc((ROOT / "samples/tickets.txt").read_text()),
            make_doc((ROOT / "samples/tickets_v2.txt").read_text()))


def _glm_reply(**present):
    return {cid: ({"present": True, "section": "S001", "quote": q, "explanation": "x"} if q else
                  {"present": False, "section": None, "quote": None, "explanation": None})
            for cid, q in present.items()}


def test_6_reused_quotes_are_not_scanned_twice_and_plan_runs_off_the_event_loop(monkeypatch):
    import app.pipeline as pl
    v1, v2 = _tickets()
    v2["session_id"] = v1["session_id"]
    law_q = "governed by and construed in accordance with the laws of the State of California"
    cap_q = "total liability under this Agreement, including under section 6, exceed the total fees paid hereunder"
    fw1 = RecordingFw(_probs(CUAD_GOVERNING_LAW=0.95), [_glm_reply(CUAD_GOVERNING_LAW=law_q)])
    asyncio.run(analyze(fw1, v1, with_numbers=False))

    scans, threads = [], {}
    real_quote = pl.check_quote
    monkeypatch.setattr(pl, "check_quote", lambda *a, **k: (scans.append(a[0]), real_quote(*a, **k))[1])
    real_td, real_plan = diff.text_diff, diff.plan_system2
    monkeypatch.setattr(diff, "text_diff", lambda *a, **k: (threads.__setitem__("text_diff", threading.get_ident()),
                                                            real_td(*a, **k))[1])
    monkeypatch.setattr(diff, "plan_system2", lambda *a, **k: (threads.__setitem__("plan", threading.get_ident()),
                                                               real_plan(*a, **k))[1])
    fw2 = RecordingFw(_probs(CUAD_GOVERNING_LAW=0.94, CUAD_CAP_ON_LIABILITY=0.9),
                      [_glm_reply(CUAD_CAP_ON_LIABILITY=cap_q)])
    evs = []

    async def run():
        async for ev in analyze_stream(fw2, v2, with_numbers=False, prev_doc=v1):
            evs.append(ev)
    asyncio.run(run())
    # the reused quote (Governing Law) was located by plan_system2 and NOT scanned again
    assert len(scans) == 1 and "total liability" in scans[0]
    # both pure-CPU steps ran in a worker thread, not on the event loop
    assert threads["text_diff"] != threading.get_ident() and threads["plan"] != threading.get_ident()
    # #15: the board's verifying flag only marks checks that get a fresh GLM call
    board = {b["id"]: b for b in next(e for e in evs if e["event"] == "board")["data"]["checks"]}
    assert board["CUAD_CAP_ON_LIABILITY"]["verifying"] is True
    assert board["CUAD_GOVERNING_LAW"]["verifying"] is False


# ================================================================ #7 check_diff / plan edges

def test_7_identical_doc_flip_without_evidence_is_untouched():
    td = {"identical": True, "changes": [], "stats": {"equal": 3, "changed": 0, "added": 0, "removed": 0}}
    v1r = {"CUAD_LIQUIDATED_DAMAGES": {"bucket": "NOT_FLAGGED", "p": 0.1, "polarity": "risk"}}
    v2r = {"CUAD_LIQUIDATED_DAMAGES": {"bucket": "CONFIRMED", "p": 0.5, "polarity": "risk"}}
    rows = diff.check_diff([_c("CUAD_LIQUIDATED_DAMAGES")], v1r, v2r, 0.162, td)
    r = rows[0]
    assert r["bucket_flip"] and r["edit_touched_clause"] is False and r["badge"] == diff.UNTOUCHED
    assert diff.summary(rows)["untouched_flips"] == 1


def test_7_plan_compares_the_unrounded_band():
    th = Thresholds(0.15, 0.3, 0.5, 0.881)            # T_hi exactly on the rounded score
    v2 = {"sections": _sections("1. LAW. Governed by the laws of the State of Delaware.")}
    row = {"p": 0.881, "present": True, "true_section": "S001",
           "quote": "Governed by the laws of the State of Delaware."}
    # stored band (from unrounded 0.88096 = mid) matches band(0.88096) = mid -> reuse
    _, reused, why, _ = diff.plan_system2([_c("CUAD_GOVERNING_LAW")],
                                          {"CUAD_GOVERNING_LAW": 0.88096}, {"CUAD_GOVERNING_LAW": {**row, "band": "mid"}},
                                          v2["sections"], lambda cid: th, 0.162)
    assert why["CUAD_GOVERNING_LAW"] == "reused:quote_unchanged" and reused
    # without the stored band the rounded 0.881 reads as high -> spurious rerun
    rerun, _, why2, _ = diff.plan_system2([_c("CUAD_GOVERNING_LAW")], {"CUAD_GOVERNING_LAW": 0.88096},
                                          {"CUAD_GOVERNING_LAW": row}, v2["sections"], lambda cid: th, 0.162)
    assert [c.id for c in rerun] == ["CUAD_GOVERNING_LAW"] and why2["CUAD_GOVERNING_LAW"].startswith("band_changed:high")


# ================================================================ #9 markdown labels + truncation

def test_9_parse_parts_accepts_markdown_wrapped_labels():
    p = negotiate.parse_parts("**EXPLANATION:** Bad clause.\n**COUNTER-WORDING:** Good clause.\n**EMAIL:** Please fix.")
    assert p == {"explanation": "Bad clause.", "counter_wording": "Good clause.", "email": "Please fix."}
    p2 = negotiate.parse_parts("## EXPLANATION: A.\n__COUNTER-WORDING__: B.\n### EMAIL:\nC.")
    assert p2 == {"explanation": "A.", "counter_wording": "B.", "email": "C."}


class TruncatedFw:
    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def stream_chat(self, payload, headers=None, retries=2, usage=None, timing=None):
        timing["ttft_s"] = timing["ttft_content_s"] = 0.2
        timing["finish_reason"] = "length"
        usage.add_response({"prompt_tokens": 300, "completion_tokens": 900}, None, 0.5)
        yield "content", "EXPLANATION: x\nCOUNTER-WORDING: Each party's liability shall not exceed"
        timing["wall_s"] = 0.5


def test_9_truncated_stream_is_flagged_on_done_advice_and_docx(monkeypatch):
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-not-a-real-key")
    monkeypatch.delenv("REPLAY_ONLY", raising=False)
    from app import main
    monkeypatch.setattr(main, "FwClient", TruncatedFw)
    c = TestClient(main.app)
    text = (ROOT / "samples/tickets.txt").read_text()
    doc_id = c.post("/api/analyze", data={"text": text}).json()["doc_id"]
    doc = main.STORE.get(doc_id)
    doc["board_rows"] = {"CUAD_UNCAPPED_LIABILITY": {
        "id": "CUAD_UNCAPPED_LIABILITY", "name": "Uncapped Liability", "polarity": "risk",
        "bucket": CONFIRMED, "quote": None, "quote_status": None, "true_section": None, "hint": []}}
    body = c.get(f"/api/negotiate/{doc_id}/CUAD_UNCAPPED_LIABILITY").text
    done = next(json.loads(l[6:]) for l in body.splitlines() if l.startswith("data: ") and '"truncated"' in l)
    assert done["truncated"] is True
    assert doc["advice"]["CUAD_UNCAPPED_LIABILITY"]["truncated"] is True
    d = c.get(f"/api/redlines/{doc_id}")
    xml = zipfile.ZipFile(io.BytesIO(d.content)).read("word/document.xml").decode()
    assert "cut short by the model" in xml


# ================================================================ #10 stream retries + in-band errors

def _client_with(handler) -> FwClient:
    fw = FwClient(api_key="test-not-a-real-key")
    fw._client = httpx.AsyncClient(base_url="https://example.invalid", transport=httpx.MockTransport(handler))
    return fw


def _sse_body(text="EXPLANATION: ok"):
    lines = ["data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}),
             "data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}),
             "data: " + json.dumps({"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5}}),
             "data: [DONE]"]
    return ("\n\n".join(lines) + "\n\n").encode()


def test_10_stream_retry_honours_retry_after(monkeypatch):
    calls, waits = [], []

    def handler(req):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "7"}, json={"error": "slow down"})
        return httpx.Response(200, content=_sse_body())

    async def fake_sleep(t):
        waits.append(t)
    monkeypatch.setattr(fwmod.asyncio, "sleep", fake_sleep)
    fw = _client_with(handler)

    async def run():
        return [x async for x in fw.stream_chat({"model": "m", "messages": []})]
    out = asyncio.run(run())
    assert out == [("content", "EXPLANATION: ok")] and waits == [7]


def test_10_in_band_error_frame_raises_instead_of_empty_done():
    body = ("data: " + json.dumps({"error": {"message": "upstream overloaded", "code": 503}}) + "\n\ndata: [DONE]\n\n").encode()
    fw = _client_with(lambda req: httpx.Response(200, content=body))

    async def run():
        return [x async for x in fw.stream_chat({"model": "m", "messages": []})]
    with pytest.raises(FwError) as e:
        asyncio.run(run())
    assert "upstream overloaded" in e.value.detail


# ================================================================ #11 regex / bound edges

def test_11_total_period_rejects_rate_phrasing():
    assert not numbers.period_in_quote("total", "The total monthly fee is $8,500 per month.")
    assert not numbers.period_in_quote("total", "A total of $50 per hour payable monthly.")
    assert numbers.period_in_quote("total", "a fixed fee of $5,000, payable monthly")
    assert numbers.period_in_quote("total", "The fee payable is $100 in total.")


@pytest.mark.parametrize("quote", [
    "This Agreement shall not be subject to automatic renewal.",
    "Neither party has the right to automatically renew this Agreement.",
])
def test_11_negation_reaches_across_more_words_but_not_punctuation(quote):
    assert numbers.auto_renew_evidence(quote) is False
    assert numbers.auto_renew_evidence("The term extends automatically for one year.") is True


def test_11_tiny_duration_is_malformed_and_zero_never_matches():
    assert not numbers.in_bounds("initial_term_months", 1e-300)
    assert not numbers.in_bounds("notice_days", 0.1)
    assert not numbers.months_in_quote(1e-300, "Initial term is 0 months.")
    assert not numbers.days_in_quote(1e-300, "notice of 0 days")
    doc = make_doc("1. TERM. Initial term is 0 months.\n\n2. OTHER. Something else entirely that is long enough.")
    f = numbers.verify_fields({"initial_term_months": {"value": 1e-300, "section": "S001",
                                                       "quote": "Initial term is 0 months."}}, doc)["initial_term_months"]
    assert f["status"] == "dropped" and f["reason"] == "malformed_value"


# ================================================================ #12 redline polish

def test_12_redline_newlines_ascii_escapes_settings_and_filename():
    assert redline._BAD_XML.pattern.isascii()
    assert redline._BAD_XML.sub("", "a\x00b�\U0001F600") == "ab�\U0001F600"
    data = redline.build_docx([{"check_name": "Cap", "section": "S001", "bucket": CONFIRMED, "original": "old",
                                "counter_wording": "New 1\nNew 2", "rationale": "r"}])
    z = zipfile.ZipFile(io.BytesIO(data))
    xml = z.read("word/document.xml").decode()
    assert "New 1</w:t><w:br/><w:t xml:space=\"preserve\">New 2" in xml
    assert "<w:trackRevisions/>" in z.read("word/settings.xml").decode()
    assert "settings.xml" in z.read("word/_rels/document.xml.rels").decode()
    assert "/word/settings.xml" in z.read("[Content_Types].xml").decode()
    import docx
    assert docx.Document(io.BytesIO(data)).paragraphs
    assert redline.safe_filename(".docx") == redline.DOWNLOAD_NAME
    assert redline.safe_filename("docx") == redline.DOWNLOAD_NAME


# ================================================================ #13 throughput on fallback

def test_13_fallback_throughput_is_flagged_as_including_reasoning():
    seen = []

    def handler(req):
        body = json.loads(req.content)
        seen.append(body.get("reasoning_effort"))
        if body.get("reasoning_effort") == "none":
            return httpx.Response(400, json={"error": "unsupported"})
        return httpx.Response(200, content=_sse_body())

    fw = _client_with(handler)
    doc = make_doc("1. LIABILITY. In no event will either party be liable for anything at all here.\n\n" + "x " * 80)
    row = {"id": "CUAD_UNCAPPED_LIABILITY", "name": "Uncapped Liability", "polarity": "risk", "bucket": CONFIRMED,
           "quote": "In no event will either party be liable", "quote_status": "verified", "true_section": "S001",
           "hint": [], "quote_approx": False}
    timing = {}

    async def run():
        return "".join([t async for t in negotiate.stream_advice(
            fw, _c("CUAD_UNCAPPED_LIABILITY"), row, doc, timing=timing)])
    asyncio.run(run())
    assert seen == ["none", None] and timing["reasoning_effort_fallback"] is True
    assert timing.get("tokens_per_s_includes_reasoning") is True


# ================================================================ #14 numbers_changes touched flag

def test_14_numbers_changes_say_whether_the_edit_touched_the_clause():
    td = {"identical": False, "changes": [{"op": "changed", "v1_section": "S001", "v2_section": "S001"}]}
    f1 = {"fee": {"status": "verified", "value": 100, "period": "month", "true_section": "S001"},
          "notice_days": {"status": "verified", "value": 30, "true_section": "S005"}}
    f2 = {"fee": {"status": "verified", "value": 200, "period": "month", "true_section": "S001"},
          "notice_days": {"status": "absent"}}
    ch = numbers_changes(f1, f2, td)
    assert ch["fee"]["edit_touched_clause"] is True
    assert ch["notice_days"]["edit_touched_clause"] is False
    assert "edit_touched_clause" not in numbers_changes(f1, f2)["fee"]        # no td, no flag


# ================================================================ #15 cleanup

def test_15_cleanup_items():
    assert "UNTOUCHED" in diff.__all__
    assert "hinted section" in negotiate.__doc__ and "add" in negotiate.__doc__
    for q in ("The fee is ₦500,000 in total.", "The fee is NGN 500,000 total.", "The fee is 500,000 naira in total."):
        assert numbers.non_usd_in_quote(q)
    doc = make_doc("1. FEES. The fee is ₦500,000 in total.\n\n2. OTHER. Something else entirely that is long enough.")
    f = numbers.verify_fields({"fee": {"amount": 500000, "period": "total", "section": "S001",
                                       "quote": "The fee is ₦500,000 in total."}}, doc)["fee"]
    assert f["status"] == "dropped" and f["reason"] == "non_usd_currency"
