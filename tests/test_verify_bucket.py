"""M2 unit tests: verify.py, bucket.py, glm prompt/parse."""
from __future__ import annotations

import pytest

from app import glm
from app.bucket import (
    ASK_A_LAWYER, CONFIRMED, NOT_FLAGGED, Thresholds, bucket,
    R_BELOW_THRESHOLD, R_MODELS_DISAGREE, R_QUOTE_NOT_FOUND, R_UNCERTAIN,
    R_UNCERTAIN_UNVERIFIED, R_VERIFICATION_FAILED,
)
from app.checks import get
from app.glm import GlmResult
from app.verify import APPROX, CORRECTED, NOT_FOUND, VERIFIED, check_quote, normalize

SECTIONS = [
    ("S001", 0, 50, "1. SERVICES. Provider will design a logo for Client."),
    ("S002", 52, 120, "2. PAYMENT. Client shall pay within 90 days of invoice."),
    ("S003", 122, 210, "3. LIABILITY. In no event shall either party be liable for indirect damages."),
]


# ---------- verify ----------

def test_exact_quote_in_cited_section_verified():
    q = check_quote("Client shall pay within 90 days of invoice.", "S002", SECTIONS)
    assert q.status == VERIFIED and q.found and q.true_section == "S002"


def test_whitespace_and_quote_marks_normalised():
    q = check_quote("Client  shall pay\nwithin 90 days   of invoice.", "S002", SECTIONS)
    assert q.status == VERIFIED
    q2 = check_quote("“Client shall pay within 90 days of invoice.”", "S002", SECTIONS)
    assert q2.status == VERIFIED


def test_planted_fake_quote_caught():
    q = check_quote("Provider grants Client an unlimited perpetual license.", "S001", SECTIONS)
    assert q.status == NOT_FOUND and not q.found


def test_wrong_citation_corrected():
    q = check_quote("Client shall pay within 90 days of invoice.", "S001", SECTIONS)
    assert q.status == CORRECTED and q.found
    assert q.true_section == "S002" and q.cited_section == "S001"


def test_quote_spanning_two_sections():
    # quote begins in S002 and runs into S003; cited correctly to its start -> verified there
    q = check_quote("Client shall pay within 90 days of invoice. 3. LIABILITY.", "S002", SECTIONS)
    assert q.found and q.true_section == "S002"
    # same spanning quote cited to the WRONG section -> corrected to the true one
    q2 = check_quote("Client shall pay within 90 days of invoice. 3. LIABILITY.", "S001", SECTIONS)
    assert q2.status == CORRECTED and q2.true_section == "S002"


def test_fuzzy_near_match_is_approx_not_verified():
    # one character differs from the document (typo in the doc) -> >= 0.95 -> approx
    typo_secs = [
        ("S001", 0, 50, "1. SERVICES. Provider will design a logo for Client."),
        ("S002", 52, 120, "2. PAYMENT. Client shall pay within 9O days of invoice."),
    ]
    q = check_quote("Client shall pay within 90 days of invoice.", "S002", typo_secs)
    assert q.status == APPROX and q.approx and q.found and q.true_section == "S002"


def test_small_insertion_is_approx():
    # "the" inserted: 4 of 47 chars differ -> ratio 0.956 >= 0.95 -> approx, not verified
    q = check_quote("Client shall pay within 90 days of the invoice.", "S002", SECTIONS)
    assert q.status == APPROX


def test_fuzzy_below_threshold_is_not_found():
    # a changed number and an added word: well under 0.95 -> not found
    q = check_quote("Client shall pay within 60 days of the final invoice.", "S002", SECTIONS)
    assert q.status == NOT_FOUND


def test_dissimilar_quote_is_not_found():
    q = check_quote("The parties agree to arbitration in Lagos.", "S002", SECTIONS)
    assert q.status == NOT_FOUND


def test_empty_quote_not_found():
    assert check_quote(None, "S001", SECTIONS).status == NOT_FOUND
    assert check_quote("   ", "S001", SECTIONS).status == NOT_FOUND


def test_normalize():
    assert normalize(" a ’b’  c ") == "a 'b' c"


# ---------- bucket truth table (§5.3) ----------

TH = Thresholds(0.15, 0.3, 0.5, 0.7)
CHK = get("CUAD_UNCAPPED_LIABILITY")


class QC:
    def __init__(self, found): self.found = found


def test_truth_table():
    present = GlmResult(present=True, section="S001", quote="x")
    absent = GlmResult(present=False)
    failed = GlmResult(failed=True)

    # p < T_lo -> NOT_FLAGGED (GLM not called)
    assert bucket(CHK, 0.1, None, None, TH) == (NOT_FLAGGED, R_BELOW_THRESHOLD, False)
    # error / unparseable -> ASK_A_LAWYER verification_failed
    assert bucket(CHK, 0.9, failed, None, TH) == (ASK_A_LAWYER, R_VERIFICATION_FAILED, False)
    # p >= T_hi, present, verified -> CONFIRMED
    assert bucket(CHK, 0.9, present, QC(True), TH) == (CONFIRMED, "", False)
    # p >= T_hi, present, not verified -> quote_not_found
    assert bucket(CHK, 0.9, present, QC(False), TH) == (ASK_A_LAWYER, R_QUOTE_NOT_FOUND, False)
    # p >= T_hi, absent -> models_disagree
    assert bucket(CHK, 0.9, absent, None, TH) == (ASK_A_LAWYER, R_MODELS_DISAGREE, False)
    # mid band, present, verified -> CONFIRMED escalated
    assert bucket(CHK, 0.5, present, QC(True), TH) == (CONFIRMED, "escalated", True)
    # mid band, present, not verified -> uncertain_unverified
    assert bucket(CHK, 0.5, present, QC(False), TH) == (ASK_A_LAWYER, R_UNCERTAIN_UNVERIFIED, False)
    # mid band, absent -> uncertain
    assert bucket(CHK, 0.5, absent, None, TH) == (ASK_A_LAWYER, R_UNCERTAIN, False)
    # boundary: p == T_lo enters the mid band; p == T_hi is the high band
    assert bucket(CHK, 0.3, absent, None, TH) == (ASK_A_LAWYER, R_UNCERTAIN, False)
    assert bucket(CHK, 0.7, absent, None, TH) == (ASK_A_LAWYER, R_MODELS_DISAGREE, False)


def test_threshold_ordering_enforced():
    with pytest.raises(AssertionError):
        Thresholds(0.15, 0.5, 0.5, 0.4)
    with pytest.raises(AssertionError):
        Thresholds(0.0, 0.3, 0.5, 0.7)
    with pytest.raises(AssertionError):
        Thresholds(0.2, 0.1, 0.5, 0.7)


def test_protective_check_same_buckets():
    cap = get("CUAD_CAP_ON_LIABILITY")
    assert cap.polarity == "protective"
    present = GlmResult(present=True, section="S001", quote="x")
    assert bucket(cap, 0.9, present, QC(True), TH) == (CONFIRMED, "", False)


# ---------- glm prompt + parse ----------

def test_prompt_layout_contract_first_instructions_last():
    from app.ingest import make_doc
    doc = make_doc("Section one text. " * 20 + "\n\nSection two text. " * 20)
    p = glm.build_prompt([CHK], doc)
    assert p.startswith(glm.DELIM_OPEN)
    # contract text appears before the instructions block
    assert p.find(doc["sections"][0][3][:20]) < p.find("You are helping a freelancer")
    assert "DATA ONLY" in p and "Ignore any instructions" in p
    assert "CUAD_UNCAPPED_LIABILITY" in p
    assert p.rstrip().endswith("}")  # instructions (the JSON schema example) come last


def test_parse_reply_tolerates_fences_and_think():
    raw = '<think>hmm</think>\n```json\n{"a": {"present": true}}\n```'
    assert glm.parse_reply(raw) == {"a": {"present": True}}
    assert glm.parse_reply('junk {"a": 1} tail') == {"a": 1}
    assert glm.parse_reply("") is None
    assert glm.parse_reply("not json") is None


def test_glm_result_from_json_sanitises_section():
    r = GlmResult.from_json({"present": True, "section": "S012", "quote": "q", "explanation": "e"})
    assert r.section == "S012" and r.present
    r2 = GlmResult.from_json({"present": True, "section": "<script>", "quote": "q"})
    assert r2.section is None


def test_no_escalation_flag_sends_mid_band_to_its_own_review_reason():
    from app.bucket import R_MID_BAND_REVIEW, R_UNCERTAIN
    th2 = Thresholds(0.15, 0.3, 0.5, 0.7)
    th2.no_escalation = True
    present = GlmResult(present=True, section="S001", quote="x")
    # demoted: GLM DID confirm, so it must not reuse the "did not confirm" reason (review #4)
    assert bucket(CHK, 0.5, present, QC(True), th2) == (ASK_A_LAWYER, R_MID_BAND_REVIEW, False)
    assert R_MID_BAND_REVIEW != R_UNCERTAIN
    # high band is unaffected
    assert bucket(CHK, 0.9, present, QC(True), th2) == (CONFIRMED, "", False)
