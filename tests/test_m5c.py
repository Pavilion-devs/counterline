"""M5c verified fix loop: candidate builder, polarity-aware verdicts, side effects,
input guards, cache, endpoint and REPLAY_ONLY behaviour. All offline."""
from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import checks as checks_mod, diff, fixloop, negotiate, redline
from app.bucket import Thresholds
from app.fw import FwUsage
from app.ingest import make_doc
from app.verify import check_quote

ROOT = Path(__file__).resolve().parent.parent
TH = Thresholds(0.15, 0.3, 0.5, 0.7)
DB = 0.1616


@pytest.fixture(autouse=True)
def fixed_thresholds(monkeypatch):
    from app import thresholds
    monkeypatch.setattr(thresholds, "thresholds_for", lambda cid: TH)
    fixloop.clear_cache()


def _c(cid):
    return checks_mod.get(cid)


def _probs(**over):
    base = {c.id: 0.02 for c in checks_mod.all_checks()}
    base.update(over)
    return base


# ================================================================ candidate builder

def _liability_doc(liability=None, extra=("2. TERM. This Agreement continues for one year.",)):
    """A hand-built doc with guaranteed separate sections (the sectionizer merges
    short paragraphs, and these tests are about spans, not sectionising)."""
    liability = liability or ("1. LIABILITY. Provider's total liability shall not exceed the fees paid in the "
                              "twelve months before the claim.")
    secs = [(f"S{i + 1:03d}", 0, 0, t) for i, t in enumerate([liability, *extra])]
    return {"sections": secs, "text": "\n\n".join(t for _, _, _, t in secs)}


def _amend_row(doc, quote):
    qc = check_quote(quote, "S001", doc["sections"])
    assert qc.status == "verified"
    return {"quote": quote, "quote_status": qc.status, "quote_approx": False, "true_section": qc.true_section,
            "quote_start": qc.start, "quote_end": qc.end, "hint": []}


def test_span_replacement_is_exact_with_real_offsets():
    doc = _liability_doc()
    quote = "Provider's total liability shall not exceed the fees paid in the twelve months before the claim."
    row = _amend_row(doc, quote)
    wording = "Each party's liability is capped at US$10,000."
    cand = fixloop.build_candidate(doc, row, wording)
    assert cand["mode"] == "amend" and cand["section_id"] == "S001"
    s1 = cand["sections"][0][3]
    assert s1 == "1. LIABILITY. " + wording
    assert cand["sections"][1][3] == doc["sections"][1][3]          # other sections untouched
    assert wording in cand["text"] and quote not in cand["text"]
    assert doc["sections"][0][3].endswith(quote)                    # the original doc isn't mutated


def test_span_replacement_handles_unicode_and_multi_section():
    doc = _liability_doc(liability="1. LIABILITY. Die Haftung ist unbegrenzt — 完全に無制限。",
                         extra=("2. FEES. The fee is $1,000 per month.", "3. TERM. One year."))
    quote = "Die Haftung ist unbegrenzt — 完全に無制限。"
    row = _amend_row(doc, quote)
    cand = fixloop.build_candidate(doc, row, "Die Haftung ist auf 1.000 € begrenzt.")
    assert cand["mode"] == "amend" and cand["sections"][0][3] == "1. LIABILITY. Die Haftung ist auf 1.000 € begrenzt."
    assert [s[3] for s in cand["sections"][1:]] == [s[3] for s in doc["sections"][1:]]


def test_approx_or_fuzzy_quote_forces_add_mode():
    doc = _liability_doc()
    quote = "Provider's total liability shall not exceed the fees paid"
    row = {"quote": quote, "quote_status": "approx", "quote_approx": True, "true_section": "S001",
           "quote_start": 16, "quote_end": 16 + len(quote), "hint": ["S001"]}
    cand = fixloop.build_candidate(doc, row, "Liability is capped at $10,000.")
    assert cand["mode"] == "add" and cand["section_id"] == "S001"
    assert cand["sections"][0][3].startswith(doc["sections"][0][3])   # original text stays verbatim
    assert cand["sections"][0][3].endswith("\n\nLiability is capped at $10,000.")
    assert cand["sections"][1][3] == doc["sections"][1][3]
    # even a legacy "corrected" status can't amend once quote_approx is set
    legacy = {**row, "quote_status": "corrected"}
    assert fixloop.build_candidate(doc, legacy, "X is capped.")["mode"] == "add"


def test_add_without_hint_appends_at_the_end_of_the_contract():
    doc = _liability_doc()
    row = {"quote": None, "quote_status": None, "quote_approx": False, "hint": []}
    cand = fixloop.build_candidate(doc, row, "Either party may terminate on 30 days' notice.")
    last = doc["sections"][-1][0]
    assert cand["mode"] == "add" and cand["section_id"] == last
    assert cand["sections"][-1][3].endswith("\n\nEither party may terminate on 30 days' notice.")
    assert cand["sections"][0][3] == doc["sections"][0][3]


def test_exact_quote_without_offsets_falls_back_to_add():
    doc = _liability_doc()
    row = {"quote": "Provider's total liability shall not exceed", "quote_status": "verified", "quote_approx": False,
           "true_section": "S001", "quote_start": None, "quote_end": None, "hint": ["S001"]}
    assert fixloop.build_candidate(doc, row, "Capped.")["mode"] == "add"


# ================================================================ verdicts

def test_polarity_direction_for_both_kinds():
    risk = fixloop.judge("risk", 0.9, 0.2, TH, DB)
    assert risk["verdict"] == fixloop.IMPROVED and risk["label"] == "Rune no longer flags this with your wording"
    prot = fixloop.judge("protective", 0.1, 0.9, TH, DB)
    assert prot["verdict"] == fixloop.IMPROVED and prot["label"] == "Rune now sees this protection"
    # the wrong direction for each polarity is "worse"
    assert fixloop.judge("risk", 0.2, 0.9, TH, DB)["verdict"] == fixloop.WORSE
    assert fixloop.judge("protective", 0.9, 0.1, TH, DB)["verdict"] == fixloop.WORSE


def test_no_change_and_borderline_and_worse_labels():
    nc = fixloop.judge("risk", 0.9, 0.85, TH, DB)
    assert nc["verdict"] == fixloop.NO_CHANGE and nc["label"] == "Rune still flags this. Consider stronger wording or a lawyer"
    nc_p = fixloop.judge("protective", 0.1, 0.2, TH, DB)
    assert nc_p["verdict"] == fixloop.NO_CHANGE and "still doesn't see this protection" in nc_p["label"]
    bl = fixloop.judge("risk", 0.32, 0.2, TH, DB)                 # mid -> below, |dp| 0.12 < 0.1616
    assert bl["verdict"] == fixloop.BORDERLINE and bl["label"] == "Band changed, but within Rune's run-to-run noise"
    w = fixloop.judge("risk", 0.2, 0.9, TH, DB)
    assert w["verdict"] == fixloop.WORSE and w["label"] == "Rune scores this wording as riskier"
    wp = fixloop.judge("protective", 0.9, 0.1, TH, DB)
    assert wp["label"] == "Rune scores this wording as weaker protection"
    # wrong direction but inside the noise: borderline, not worse
    assert fixloop.judge("risk", 0.68, 0.71, TH, DB)["verdict"] == fixloop.BORDERLINE


def test_deadband_boundary():
    # |dp| == deadband counts as improved; one 0.0001 under is borderline
    at = fixloop.judge("risk", 0.3, 0.3 - DB, TH, DB)
    assert at["verdict"] == fixloop.IMPROVED and at["band_before"] == "mid" and at["band_after"] == "below"
    under = fixloop.judge("risk", 0.3, 0.3 - DB + 0.0001, TH, DB)
    assert under["verdict"] == fixloop.BORDERLINE
    # the deadband comes from the jitter file (0.1616), never typed in
    assert diff.deadband()["value"] == pytest.approx(0.1616)


# ================================================================ side effects

def test_side_effects_report_worse_moves_by_deadband_only():
    cs = list(checks_mod.all_checks())
    before = _probs(CUAD_UNCAPPED_LIABILITY=0.9, FRN_KILL_FEE=0.9, CUAD_NON_COMPETE=0.2, CUAD_GOVERNING_LAW=0.1,
                    CUAD_EXCLUSIVITY=0.68, CUAD_AUDIT_RIGHTS=0.9)
    after = _probs(CUAD_UNCAPPED_LIABILITY=0.2, FRN_KILL_FEE=0.2, CUAD_NON_COMPETE=0.9, CUAD_GOVERNING_LAW=0.9,
                   CUAD_EXCLUSIVITY=0.71, CUAD_AUDIT_RIGHTS=0.1)
    se = fixloop.side_effects(cs, "CUAD_UNCAPPED_LIABILITY", before, after, lambda cid: TH, DB)
    ids = {x["id"] for x in se}
    assert ids == {"CUAD_NON_COMPETE", "FRN_KILL_FEE"}
    # protective that dropped (worse), risk that rose (worse); info, improving, and within-noise moves excluded
    assert "CUAD_GOVERNING_LAW" not in ids and "CUAD_EXCLUSIVITY" not in ids and "CUAD_AUDIT_RIGHTS" not in ids
    by = {x["id"]: x for x in se}
    assert by["CUAD_NON_COMPETE"]["band_before"] == "below" and by["CUAD_NON_COMPETE"]["band_after"] == "high"
    assert by["FRN_KILL_FEE"]["polarity"] == "protective"


# ================================================================ input guards

def test_clean_wording_strips_control_chars_and_caps_length():
    assert fixloop.clean_wording("  Cap \x00liability\x07 at $10,000.\r\nLine 2  ") == "Cap liability at $10,000.\nLine 2"
    for bad in ("", "   ", "\x00\x01", None, 42):
        with pytest.raises(ValueError):
            fixloop.clean_wording(bad)
    with pytest.raises(ValueError):
        fixloop.clean_wording("x" * (fixloop.MAX_WORDING + 1))
    assert len(fixloop.clean_wording("x" * fixloop.MAX_WORDING)) == fixloop.MAX_WORDING


# ================================================================ endpoint

class FakePreviewFw:
    """Stands in for Fireworks: returns `after` probs when the wording is in the state,
    else `before`. Records each call's session id; both variants meet at a barrier on
    their first call, so the test fails if the two Rune runs are not concurrent."""
    before: dict = {}
    after: dict = {}
    wording: str = ""
    calls: list = []
    barrier: asyncio.Barrier | None = None
    fail: bool = False
    _seen: set | None = None

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def post(self, path, payload, headers=None, retries=4, usage=None):
        usage = usage if usage is not None else FwUsage()
        usage.add_response({"input_tokens": 800}, 0.05, 0.05)
        if self.fail:
            raise RuntimeError("boom")
        sid = (headers or {}).get("x-session-affinity")
        state_text = " ".join(s["text"] for s in payload["state"]["contract_sections"])
        cand = self.wording in state_text
        type(self).calls.append((sid, cand))
        if self.barrier is not None and sid not in self._seen:
            self._seen.add(sid)
            await asyncio.wait_for(self.barrier.wait(), 2.0)
        probs = self.after if cand else self.before
        qs = payload["questions"]
        return {"answers": {k: {"noul": probs[k]} for k in qs if k in probs}}


@pytest.fixture
def live_client(monkeypatch):
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-not-a-real-key")
    monkeypatch.delenv("REPLAY_ONLY", raising=False)
    from app import main
    return TestClient(main.app), main


def _setup_doc(main, wording="Each party's total liability shall not exceed the fees paid in the prior 12 months."):
    text = (ROOT / "samples/tickets.txt").read_text()
    doc = make_doc(text)
    sec = next(s for s in doc["sections"] if "No Consequential Damages" in s[3])
    q = "Except for claims arising under section 6, in no event will either party be liable"
    st = sec[3].index(q)
    doc["board_rows"] = {
        "CUAD_UNCAPPED_LIABILITY": {"id": "CUAD_UNCAPPED_LIABILITY", "name": "Uncapped Liability", "polarity": "risk",
                                    "bucket": "CONFIRMED", "quote": q, "quote_status": "verified", "quote_approx": False,
                                    "true_section": sec[0], "quote_start": st, "quote_end": st + len(q), "hint": [],
                                    "p": 0.9},
        "CUAD_GOVERNING_LAW": {"id": "CUAD_GOVERNING_LAW", "name": "Governing Law", "polarity": "info",
                               "bucket": "NOT_FLAGGED", "p": 0.02},
    }
    doc["advice"] = {"CUAD_UNCAPPED_LIABILITY": {"explanation": "why", "counter_wording": wording, "email": "hi",
                                                 "mode": "amend", "section": sec[0], "original": q}}
    main.STORE.put(doc)
    return doc


def _install_fw(monkeypatch, main, before, after, wording, barrier=None):
    FakePreviewFw.before, FakePreviewFw.after, FakePreviewFw.wording = before, after, wording
    FakePreviewFw.calls, FakePreviewFw.barrier, FakePreviewFw.fail = [], barrier, False
    FakePreviewFw._seen = set()
    monkeypatch.setattr(main, "FwClient", FakePreviewFw)


def test_preview_endpoint_runs_both_variants_concurrently_with_fresh_sessions(live_client, monkeypatch):
    c, main = live_client
    wording = "Each party's total liability shall not exceed the fees paid in the prior 12 months."
    doc = _setup_doc(main, wording)
    before = _probs(CUAD_UNCAPPED_LIABILITY=0.9, FRN_KILL_FEE=0.9, CUAD_NON_COMPETE=0.2)
    after = _probs(CUAD_UNCAPPED_LIABILITY=0.2, FRN_KILL_FEE=0.2, CUAD_NON_COMPETE=0.9)
    barrier = asyncio.Barrier(2)
    _install_fw(monkeypatch, main, before, after, wording, barrier=barrier)
    r = c.post(f"/api/preview/{doc['doc_id']}/CUAD_UNCAPPED_LIABILITY")
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["verdict"] == "improved" and res["label"] == "Rune no longer flags this with your wording"
    assert res["p_before"] == 0.9 and res["p_after"] == 0.2 and res["band_before"] == "high" and res["band_after"] == "below"
    assert res["board_p"] == 0.9 and res["deadband"] == pytest.approx(0.1616)
    assert res["mode"] == "amend" and res["section_id"] == doc["board_rows"]["CUAD_UNCAPPED_LIABILITY"]["true_section"]
    assert res["disclaimer"] == fixloop.DISCLAIMER and "Not legal advice" in res["disclaimer"]
    assert "fixed" not in res["label"].lower() and "safe" not in res["label"].lower()
    assert {x["id"] for x in res["side_effects"]} == {"FRN_KILL_FEE", "CUAD_NON_COMPETE"}
    assert res["side_effect_text"] == ("This wording may add risk: Non-Compete; "
                                       "may weaken protection: Kill fee if the client cancels early")
    assert res["server_time_s"] > 0 and res["wall_time_s"] >= 0 and res["cached"] is False
    # fresh session ids, one per variant, never the document's sticky cache
    sids = {sid for sid, _ in FakePreviewFw.calls}
    assert len(sids) == 2 and doc["session_id"] not in sids
    assert {cand for _, cand in FakePreviewFw.calls} == {True, False}
    # the board is NOT changed by a preview
    assert main.STORE.get(doc["doc_id"])["board_rows"]["CUAD_UNCAPPED_LIABILITY"]["bucket"] == "CONFIRMED"
    # the preview of the stored wording is remembered for the .docx
    assert doc["advice"]["CUAD_UNCAPPED_LIABILITY"]["preview"]["verdict"] == "improved"
    d = c.get(f"/api/redlines/{doc['doc_id']}")
    xml = zipfile.ZipFile(io.BytesIO(d.content)).read("word/document.xml").decode()
    assert "Rune preview: high band → below threshold, p 0.9 → 0.2 (improved)." in xml and "Rune's preview score with this wording" in xml


def test_preview_custom_wording_and_cache_hit(live_client, monkeypatch):
    c, main = live_client
    wording = "Each party's total liability shall not exceed the fees paid in the prior 12 months."
    doc = _setup_doc(main, wording)
    mine = "Liability is capped at $5,000."
    _install_fw(monkeypatch, main, _probs(CUAD_UNCAPPED_LIABILITY=0.9), _probs(CUAD_UNCAPPED_LIABILITY=0.85), mine)
    r1 = c.post(f"/api/preview/{doc['doc_id']}/CUAD_UNCAPPED_LIABILITY", json={"wording": "  " + mine + "\x00 "})
    assert r1.status_code == 200 and r1.json()["verdict"] == "no_change" and r1.json()["cached"] is False
    n = len(FakePreviewFw.calls)
    r2 = c.post(f"/api/preview/{doc['doc_id']}/CUAD_UNCAPPED_LIABILITY", json={"wording": mine})
    assert r2.status_code == 200 and r2.json()["cached"] is True and r2.json()["verdict"] == "no_change"
    assert len(FakePreviewFw.calls) == n                       # second call: no Rune calls
    assert "preview" not in doc["advice"]["CUAD_UNCAPPED_LIABILITY"]   # custom wording: docx stays about the stored wording


def test_preview_bad_input_and_ids_are_400_404_409_never_500(live_client, monkeypatch):
    c, main = live_client
    doc = _setup_doc(main)
    did = doc["doc_id"]
    assert c.post("/api/preview/nope/CUAD_UNCAPPED_LIABILITY").status_code == 404
    assert c.post(f"/api/preview/{did}/NOPE").status_code == 404
    assert c.post(f"/api/preview/{did}/CUAD_GOVERNING_LAW").status_code == 400            # info check
    assert c.post(f"/api/preview/{did}/CUAD_UNCAPPED_LIABILITY", json={"wording": ""}).status_code == 400
    assert c.post(f"/api/preview/{did}/CUAD_UNCAPPED_LIABILITY", json={"wording": "  \x00 "}).status_code == 400
    assert c.post(f"/api/preview/{did}/CUAD_UNCAPPED_LIABILITY",
                  json={"wording": "x" * (fixloop.MAX_WORDING + 1)}).status_code == 400
    assert c.post(f"/api/preview/{did}/CUAD_UNCAPPED_LIABILITY", json={"wording": 42}).status_code == 422
    # no advice yet and no wording -> 409; board not finished -> 409
    doc["advice"] = {}
    assert c.post(f"/api/preview/{did}/CUAD_UNCAPPED_LIABILITY").status_code == 409
    doc["board_rows"] = {}
    assert c.post(f"/api/preview/{did}/CUAD_UNCAPPED_LIABILITY", json={"wording": "x"}).status_code == 409
    # a failing Rune call is a clean 502, not a 500
    doc2 = _setup_doc(main)
    FakePreviewFw.fail = True
    monkeypatch.setattr(main, "FwClient", FakePreviewFw)
    r = c.post(f"/api/preview/{doc2['doc_id']}/CUAD_UNCAPPED_LIABILITY")
    assert r.status_code == 502 and "boom" in r.json()["detail"]


def test_preview_replay_only_serves_recorded_or_says_live_only(monkeypatch, tmp_path):
    monkeypatch.setenv("REPLAY_ONLY", "1")
    from app import main
    c = TestClient(main.app)
    # nothing recorded: a clean live-only message, never a raw 404/409
    monkeypatch.setattr(fixloop, "PREVIEWS_PATH", tmp_path / "none.json")
    r = c.post("/api/preview/tickets/CUAD_UNCAPPED_LIABILITY")
    assert r.status_code == 200
    assert r.json()["available"] is False and r.json()["live_only"] is True
    assert "Live mode, local with your key" in r.json()["message"]
    # a recorded preview is served with the RECORDED REPLAY badge
    p = tmp_path / "previews.json"
    p.write_text(json.dumps({"tickets/CUAD_UNCAPPED_LIABILITY": {
        "check_id": "CUAD_UNCAPPED_LIABILITY", "verdict": "improved", "label": "Rune no longer flags this with your wording",
        "p_before": 0.9, "p_after": 0.1, "disclaimer": fixloop.DISCLAIMER}}))
    monkeypatch.setattr(fixloop, "PREVIEWS_PATH", p)
    r = c.post("/api/preview/tickets/CUAD_UNCAPPED_LIABILITY")
    assert r.status_code == 200 and r.json()["recorded_replay"] is True and r.json()["badge"] == "RECORDED REPLAY"
    assert r.json()["verdict"] == "improved"
    # custom wording can't be previewed in replay mode
    r = c.post("/api/preview/tickets/CUAD_UNCAPPED_LIABILITY", json={"wording": "my own wording"})
    assert r.json()["available"] is False and r.json()["live_only"] is True


def test_redline_shows_the_preview_line_only_when_improved():
    base = {"check_name": "Uncapped Liability", "section": "S007", "bucket": "CONFIRMED", "original": "old",
            "counter_wording": "new", "rationale": "r"}
    pv = {"verdict": "improved", "p_before": 0.85, "p_after": 0.12, "disclaimer": fixloop.DISCLAIMER}
    xml = zipfile.ZipFile(io.BytesIO(redline.build_docx([{**base, "preview": pv}]))).read("word/document.xml").decode()
    assert "Rune preview: p 0.85 → 0.12 (improved)." in xml and "Not legal advice, and not re-checked by GLM" in xml
    for v in ("no_change", "borderline", "worse"):
        xml2 = zipfile.ZipFile(io.BytesIO(redline.build_docx([{**base, "preview": {**pv, "verdict": v}}]))).read("word/document.xml").decode()
        assert "Rune preview:" not in xml2


def test_benchmark_reports_the_fix_loop_verdict_counts():
    from eval import report
    fl = json.loads((ROOT / "eval/results/fixloop_live.json").read_text())
    md = report.build()
    assert "## Verified fix loop (M5c)" in md
    assert "Rune's preview score with this wording. Not legal advice, and not re-checked by GLM" in md
    for label in ("improved (band moves the right way, ≥ deadband)",
                  "borderline (band moved either way, within run-to-run noise)",
                  "no change (same band)", "worse (wrong way, ≥ deadband)"):
        assert label in md
    # every count comes from the saved evidence file, none typed by hand
    assert f": {fl['summary']['n_previewed']} (check, contract) pairs" in md
    for v, n in fl["summary"]["verdict_counts"].items():
        shown = {"no_change": "no change"}.get(v, v)
        row = [l for l in md.splitlines() if l.startswith(f"| {shown}")]
        assert row and row[0].endswith(f"| {n} |")          # the "All" column
