"""E0 engine fix pass: one test (or more) per review item. All offline: a fake
Fireworks client stands in for the API."""
from __future__ import annotations

import asyncio
import json
import time
from contextlib import aclosing

import pytest

from app import checks as checks_mod, rune
from app.bucket import ASK_A_LAWYER, R_QUOTE_NOT_FOUND, R_VERIFICATION_FAILED
from app.fw import FwError, FwRetryable400, FwUsage
from app.glm import GlmResult
from app.ingest import make_doc, sectionize
from app.pipeline import analyze, analyze_stream
from app.verify import NOT_FOUND, VERIFIED, _offsets_in_section, check_quote

@pytest.fixture(autouse=True)
def fixed_thresholds(monkeypatch):
    """These tests are about pipeline behaviour, not tuning: pin thresholds so a
    retune of app/thresholds.json can't change what they exercise."""
    from app import thresholds
    from app.bucket import Thresholds

    def fixed(cid):
        return Thresholds(0.15, 0.3, 0.5, 0.7) if cid.startswith("FRN_") else Thresholds(0.15, 0.15, 0.5, 0.7)

    monkeypatch.setattr(thresholds, "thresholds_for", fixed)


CONTRACT = "\n\n".join([
    "1. SERVICES. Provider will design a website for Client.",
    "2. PAYMENT. Client shall pay each invoice within 90 days of receipt.",
    "3. LIABILITY. The total liability of either party shall not exceed the fees paid.",
    "4. LAW. This Agreement is governed by the laws of the State of Delaware.",
] * 3)


class FakeFw:
    """Answers /systemone from `probs` (missing ids are omitted from the reply) and
    /chat/completions from a script of replies: a dict (GLM JSON), a str (raw
    content) or an Exception (raised). Optional per-path delays."""

    def __init__(self, probs: dict, glm_script: list, delays: dict | None = None):
        self.probs, self.script = probs, list(glm_script)
        self.delays = delays or {}
        self.glm_cancelled = False

    async def post(self, path, payload, headers=None, retries=4, usage=None):
        usage = usage if usage is not None else FwUsage()
        if path == "/systemone":
            qs = payload["questions"]
            kind = next(iter(qs.values()))["type"]
            await asyncio.sleep(self.delays.get(kind, 0))
            usage.add_response({"input_tokens": 1000}, 0.05, 0.05)
            if kind == "noul":
                return {"answers": {k: {"noul": self.probs[k]} for k in qs if k in self.probs}}
            return {"answers": {k: {"probabilities": {"S001": 0.9, "none": 0.1}} for k in qs}}
        # chat/completions
        try:
            await asyncio.sleep(self.delays.get("glm", 0))
        except asyncio.CancelledError:
            self.glm_cancelled = True
            raise
        step = self.script.pop(0)
        usage.add_response({"prompt_tokens": 2000, "completion_tokens": 300}, 1.0, 1.0)
        if isinstance(step, Exception):
            raise step
        content = step if isinstance(step, str) else json.dumps(step)
        return {"choices": [{"message": {"content": content}}]}


def _doc():
    d = make_doc(CONTRACT)
    return d


def _probs(default=0.01, **over):
    p = {c.id: default for c in checks_mod.all_checks()}
    p.update(over)
    return p


async def _collect(fw, doc, with_numbers=False):
    evs = []
    async for ev in analyze_stream(fw, doc, with_numbers=with_numbers):
        evs.append(ev)
    return evs


# ---------------- #1 errors, spend and wall time ----------------

def test_1_attempt1_spend_and_system2_error_survive():
    # attempt 1 unparseable (forces the 16000 retry), attempt 2 raises
    fw = FakeFw(_probs(CUAD_GOVERNING_LAW=0.99), ["not json at all", FwError(503, "overloaded")])
    evs = asyncio.run(_collect(fw, _doc()))
    names = [e["event"] for e in evs]
    assert "system2_error" in names
    done = evs[-1]["data"]
    assert any("system2" in e for e in done["errors"])          # error reported in done
    glm_one_call = (2000 * 0.15 + 300 * 0.50) / 1e6
    assert done["cost_usd"] >= glm_one_call                      # attempt 1 spend kept
    row = next(e for e in evs if e["event"] == "confirm")["data"]["rows"]["CUAD_GOVERNING_LAW"]
    assert row["bucket"] == ASK_A_LAWYER and row["reason"] == R_VERIFICATION_FAILED


def test_1_analyze_accumulates_errors():
    fw = FakeFw(_probs(CUAD_GOVERNING_LAW=0.99), ["junk", FwError(503, "down")])
    res = asyncio.run(analyze(fw, _doc(), with_numbers=False))
    assert any("system2" in e for e in res["errors"])
    assert len(res["errors"]) == len(set(res["errors"]))        # no duplicates either


def test_1_total_wall_is_measured_not_summed():
    # Pass 2 and System 2 each take 0.3 s in parallel: measured wall ~0.3, a sum would be >= 0.6
    fw = FakeFw(_probs(CUAD_GOVERNING_LAW=0.99),
                [{"CUAD_GOVERNING_LAW": {"present": True, "section": "S001",
                                         "quote": "governed by the laws of the State of Delaware",
                                         "explanation": "x"}}],
                delays={"choice": 0.3, "glm": 0.3})
    done = asyncio.run(_collect(fw, _doc()))[-1]["data"]
    assert done["timings"]["total_wall_s"] < 0.55


# ---------------- #2 missing Rune answers ----------------

def test_2_missing_rune_check_is_ask_a_lawyer_not_absent():
    probs = _probs()
    del probs["CUAD_UNCAPPED_LIABILITY"]   # Rune returns no answer for it
    fw = FakeFw(probs, [])
    evs = asyncio.run(_collect(fw, _doc()))
    board = next(e for e in evs if e["event"] == "board")["data"]
    assert "CUAD_UNCAPPED_LIABILITY" in board["missing"]
    brief = next(c for c in board["checks"] if c["id"] == "CUAD_UNCAPPED_LIABILITY")
    assert brief["p"] is None
    row = next(e for e in evs if e["event"] == "confirm")["data"]["rows"]["CUAD_UNCAPPED_LIABILITY"]
    assert row["bucket"] == ASK_A_LAWYER and row["reason"] == R_VERIFICATION_FAILED
    assert "detect_missing:CUAD_UNCAPPED_LIABILITY" in evs[-1]["data"]["errors"]


class SingleQuestion400:
    """400s whenever the batch contains `bad` and has more than... any size: `bad` alone always fails."""
    def __init__(self, bad):
        self.bad, self.sent = bad, []

    async def post(self, path, payload, headers=None, retries=4, usage=None):
        qs = payload["questions"]
        q0 = next(iter(qs.values()))
        bare = q0["type"] == "choice" and all(k == v for k, v in q0["criteria"].items() if k != "none")
        self.sent.append((list(qs), bare))
        if self.bad in qs:
            raise FwRetryable400("packed branch span exceeds limit 16384")
        usage.add_response({"input_tokens": 10}, 0.01, 0.01)
        kind = next(iter(qs.values()))["type"]
        if kind == "noul":
            return {"answers": {k: {"noul": 0.5} for k in qs}}
        return {"answers": {k: {"probabilities": {"S001": 0.8, "none": 0.2}} for k in qs}}


def test_2_detect_names_the_failing_check_and_keeps_the_rest():
    doc = _doc()
    cs = list(checks_mod.all_checks())
    fw = SingleQuestion400("CUAD_NON_COMPETE")
    probs, usage = asyncio.run(rune.detect(fw, cs, doc, "s"))
    assert "CUAD_NON_COMPETE" not in probs
    assert len(probs) == len(cs) - 1                       # the rest of the batch survived
    assert "detect_missing:CUAD_NON_COMPETE" in usage.errors


def test_2_locate_retries_only_the_failed_check():
    doc = _doc()
    cs = list(checks_mod.all_checks())[:6]
    fw = SingleQuestion400("CUAD_NON_COMPETE")
    top3, usage = asyncio.run(rune.locate(fw, cs, doc, "s"))
    bare_retries = [ids for ids, bare in fw.sent if bare]
    assert bare_retries == [["CUAD_NON_COMPETE"]]       # only the failed check, exactly once
    assert top3["CUAD_UNCAPPED_LIABILITY"] == ["S001"]
    assert top3["CUAD_NON_COMPETE"] == [] and "hint_unavailable:CUAD_NON_COMPETE" in usage.errors


# ---------------- #3 fast quote search ----------------

def test_3_unfound_quote_on_120k_contract_is_fast():
    words = ("the provider shall deliver services under this agreement subject to terms "
             "and conditions set forth herein including payment schedules ").split()
    text = " ".join(words[i % len(words)] + (str(i) if i % 7 == 0 else "") for i in range(20000))[:120_000]
    secs = sectionize("\n\n".join(text[i:i + 800] for i in range(0, len(text), 800)))
    fake = ("Licensee hereby irrevocably assigns all worldwide patent rights to the Licensor "
            "without any further consideration whatsoever upon signature of this document")
    t0 = time.perf_counter()
    for _ in range(3):
        assert check_quote(fake, "S001", secs).status == NOT_FOUND
    per_quote = (time.perf_counter() - t0) / 3
    assert per_quote < 0.25, per_quote   # review measured 2.8 s before the fix


def test_3_fuzzy_still_found_in_big_text():
    filler = "\n\n".join(f"Clause {i}. Standard boilerplate text number {i} for padding." for i in range(1500))
    target = "The Client shall pay all undisputed invoices within ninety (90) days of receipt."
    secs = sectionize(filler + "\n\n" + target)
    q = check_quote("The Client shall pay all undisputed invoices within ninety (90) day of receipt.", None, secs)
    assert q.found and q.approx


# ---------------- #4 ligatures ----------------

def test_4_ligature_highlight_lands_on_the_right_text():
    text = "The ﬁnancial liability is unlimited."
    st, en = _offsets_in_section("unlimited", text)
    assert text[st:en] == "unlimited"
    st, en = _offsets_in_section("financial liability", text)
    assert text[st:en] == "ﬁnancial liability"


def test_4_ligature_quote_verifies_end_to_end():
    secs = [("S001", 0, 40, "The ﬁnancial liability of Provider is unlimited in amount.")]
    q = check_quote("financial liability of Provider is unlimited", "S001", secs)
    assert q.status == VERIFIED
    assert secs[0][3][q.start:q.end] == "ﬁnancial liability of Provider is unlimited"


# ---------------- #5 strict booleans ----------------

@pytest.mark.parametrize("raw,present,failed", [
    ({"present": True}, True, False),
    ({"present": False}, False, False),
    ({"present": "false"}, False, False),
    ({"present": "TRUE"}, True, False),
    ({"present": "no"}, False, True),
    ({"present": 1}, False, True),
    ({}, False, True),
])
def test_5_present_parsed_strictly(raw, present, failed):
    r = GlmResult.from_json(raw)
    assert r.failed is failed
    if not failed:
        assert r.present is present


# ---------------- #6 present with no quote ----------------

def test_6_present_without_quote_is_not_found_not_silent():
    fw = FakeFw(_probs(CUAD_GOVERNING_LAW=0.99),
                [{"CUAD_GOVERNING_LAW": {"present": True, "section": "S001", "quote": None, "explanation": "x"}}])
    evs = asyncio.run(_collect(fw, _doc()))
    row = next(e for e in evs if e["event"] == "confirm")["data"]["rows"]["CUAD_GOVERNING_LAW"]
    assert row["quote_status"] == NOT_FOUND
    assert row["bucket"] == ASK_A_LAWYER and row["reason"] == R_QUOTE_NOT_FOUND


# ---------------- #7 kill fee is protective ----------------

def test_7_kill_fee_is_protective():
    ids = {c.id for c in checks_mod.all_checks()}
    assert "FRN_NO_KILL_FEE" not in ids
    kf = checks_mod.get("FRN_KILL_FEE")
    assert kf.polarity == "protective" and not kf.benchmarked
    from app import thresholds
    assert "FRN_KILL_FEE" in thresholds.load()["per_check"]


# ---------------- verifying flag on the board ----------------

def test_board_rows_carry_verifying_flag():
    fw = FakeFw(_probs(CUAD_GOVERNING_LAW=0.99, FRN_PAYMENT_TERMS=0.2),
                [{"CUAD_GOVERNING_LAW": {"present": False, "section": None, "quote": None, "explanation": None}}])
    evs = asyncio.run(_collect(fw, _doc()))
    board = {c["id"]: c for c in next(e for e in evs if e["event"] == "board")["data"]["checks"]}
    assert board["CUAD_GOVERNING_LAW"]["verifying"] is True     # p >= T_lo
    assert board["FRN_PAYMENT_TERMS"]["verifying"] is False     # 0.2 < freelancer T_lo 0.3
    assert board["CUAD_NON_COMPETE"]["verifying"] is False


# ---------------- #14 cancel on disconnect ----------------

def test_14_closing_the_stream_cancels_pending_glm():
    fw = FakeFw(_probs(CUAD_GOVERNING_LAW=0.99), [{}], delays={"glm": 5})

    async def run():
        async with aclosing(analyze_stream(fw, _doc())) as evs:
            async for ev in evs:
                if ev["event"] == "hints":
                    break           # the browser went away mid-verification
        await asyncio.sleep(0)

    t0 = time.perf_counter()
    asyncio.run(run())
    assert time.perf_counter() - t0 < 2      # did not wait out the 5 s GLM call
    assert fw.glm_cancelled


# ---------------- #12 single-newline PDFs ----------------

def test_12_single_newline_text_gets_numbered_sections():
    body = "\n".join(f"{i}. CLAUSE {i}. " + "The parties agree to the following terms. " * 6 for i in range(1, 30))
    assert "\n\n" not in body and len(body) > 4000
    secs = sectionize(body)
    assert len(secs) > 5
    assert secs[1][3].startswith("2.") or secs[1][3][0].isdigit()


def test_12_no_headings_falls_back_to_line_chunks():
    body = "\n".join("plain line of contract text without any numbering at all here" for _ in range(200))
    secs = sectionize(body)
    assert len(secs) >= 5
    assert all(len(s[3]) <= 1600 for s in secs)


def test_12_normal_paragraphs_unchanged():
    text = "\n\n".join("para " + str(i) + " " + "y" * 80 for i in range(40))
    assert sectionize(text) == sectionize(text)          # deterministic
    assert len(sectionize(text)) < 40                    # merged as before, no fallback


# ---------------- #17 / #18 hygiene ----------------

def test_17_checks_yaml_base_rate_wording():
    raw = (checks_mod.CHECKS_PATH).read_text()
    assert "~79% of CUAD test contracts (n=87)" in raw
    assert "of contracts. It decides" not in raw


def test_18_dead_code_removed():
    import inspect
    from app import ingest, main
    assert "AnalyzeText" not in inspect.getsource(main)
    assert "from .checks import" not in inspect.getsource(ingest)


# ---------------- M5a: numbers event in the pipeline

def test_m5a_numbers_event_after_confirm_with_verified_math():
    contract = "\n\n".join([
        "1. TERM. This Agreement is entered into as of January 15, 2026 and continues for twelve (12) months.",
        "2. FEES. Client shall pay a monthly fee of $6,000. Invoices are due within sixty (60) days of receipt.",
        "3. RENEWAL. This Agreement renews for successive one (1) year terms unless either party gives thirty (30) days notice.",
    ] * 2)
    doc = make_doc(contract)
    m2 = {"CUAD_GOVERNING_LAW": {"present": False, "section": None, "quote": None, "explanation": None}}
    m5a = {
        "fee": {"amount": 6000, "period": "month", "quote": "Client shall pay a monthly fee of $6,000.", "section": "S001"},
        "payment_days": {"value": 60, "quote": "Invoices are due within sixty (60) days of receipt.", "section": "S001"},
        "liability_cap": None,
        "notice_days": {"value": 30, "quote": "renews for successive one (1) year terms unless either party gives thirty (30) days notice", "section": "S001"},
        "renewal_term_months": {"value": 12, "quote": "renews for successive one (1) year terms", "section": "S001"},
        "initial_term_months": {"value": 12, "quote": "continues for twelve (12) months", "section": "S001"},
        "start_date": {"value": "2026-01-15", "quote": "entered into as of January 15, 2026", "section": "S001"},
    }
    fw = FakeFw(_probs(CUAD_GOVERNING_LAW=0.99), [m2, m5a])
    evs = asyncio.run(_collect(fw, doc, with_numbers=True))
    names = [e["event"] for e in evs]
    assert names.index("confirm") < names.index("numbers") < names.index("done")
    n = next(e for e in evs if e["event"] == "numbers")["data"]
    assert n["status"] == "ok"
    assert all(n["fields"][k]["status"] == "verified" for k in ("fee", "payment_days", "notice_days",
                                                                "renewal_term_months", "initial_term_months", "start_date"))
    assert n["fields"]["liability_cap"]["status"] == "absent"
    lines = {l["id"]: l for l in n["computed"]["lines"]}
    assert lines["payment"]["amount_outstanding"] == pytest.approx(12000)     # code, not the model
    assert lines["renewal"]["available"] and lines["liability"]["available"] is False
    assert n["cost_usd"] > 0 and evs[-1]["data"]["cost_usd"] >= n["cost_usd"]


def test_m5a_numbers_failure_never_breaks_the_board():
    fw = FakeFw(_probs(CUAD_GOVERNING_LAW=0.99),
                [{"CUAD_GOVERNING_LAW": {"present": False, "section": None, "quote": None, "explanation": None}},
                 FwError(503, "down")])
    evs = asyncio.run(_collect(fw, _doc(), with_numbers=True))
    names = [e["event"] for e in evs]
    assert "confirm" in names and names[-1] == "done"
    assert next(e for e in evs if e["event"] == "numbers")["data"]["status"] == "error"
    assert any(e.startswith("numbers:") for e in evs[-1]["data"]["errors"])
