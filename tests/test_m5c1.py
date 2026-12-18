"""M5c.1 fix pass: one test per review finding and per row of the label table.
All offline, $0."""
from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import checks as checks_mod, config, diff, fixloop, negotiate, numbers, redline
from app.bucket import Thresholds
from app.verify import check_quote

ROOT = Path(__file__).resolve().parent.parent
TH = Thresholds(0.15, 0.3, 0.5, 0.7)      # T_lo 0.3, T_hi 0.7
DB = 0.1616


@pytest.fixture(autouse=True)
def fixed_thresholds(monkeypatch):
    from app import thresholds
    monkeypatch.setattr(thresholds, "thresholds_for", lambda cid: TH)
    fixloop.clear_cache()


def _c(cid):
    return checks_mod.get(cid)


def _sections(*texts):
    return [(f"S{i + 1:03d}", 0, 0, t) for i, t in enumerate(texts)]


# ================================================================ #2 the label table (one test per row)

LABEL_TABLE = [
    # polarity, p_before, p_after, verdict, label
    ("risk", 0.90, 0.10, "improved", "Rune no longer flags this with your wording"),
    ("risk", 0.99, 0.50, "improved", "Lower risk: moved from flagged to the review band"),
    ("risk", 0.90, 0.85, "no_change", "Rune still flags this. Consider stronger wording or a lawyer"),
    ("risk", 0.65, 0.35, "no_change", "Score fell (0.65 → 0.35) but is still in the review band"),
    ("risk", 0.50, 0.45, "no_change", "Still in the review band"),
    ("risk", 0.05, 0.01, "no_change", "Rune didn't flag this before or after"),
    ("protective", 0.10, 0.90, "improved", "Rune now sees this protection"),
    ("protective", 0.10, 0.50, "improved", "Rune partly sees this protection (review band)"),
    ("protective", 0.867, 0.9999, "no_change", "Rune already sees this protection"),
    ("protective", 0.35, 0.65, "no_change", "Score rose (0.35 → 0.65) but is still in the review band"),
    ("protective", 0.10, 0.20, "no_change",
     "Rune still doesn't see this protection. Consider stronger wording or a lawyer"),
    ("risk", 0.68, 0.71, "borderline", "Band changed, but within Rune's run-to-run noise"),          # wrong way
    ("protective", 0.28, 0.31, "borderline", "Band changed, but within Rune's run-to-run noise"),    # right way
    ("risk", 0.20, 0.90, "worse", "Rune scores this wording as riskier"),
    ("protective", 0.90, 0.10, "worse", "Rune scores this wording as weaker protection"),
]


@pytest.mark.parametrize("polarity,p0,p1,verdict,label", LABEL_TABLE,
                         ids=[f"{r[0]}-{r[3]}-{r[1]}-{r[2]}" for r in LABEL_TABLE])
def test_2_label_table_row(polarity, p0, p1, verdict, label):
    v = fixloop.judge(polarity, p0, p1, TH, DB)
    assert v["verdict"] == verdict and v["label"] == label


def test_2_labels_never_contradict_the_band_after():
    # the live repro: protective high -> high used to say "still doesn't see this protection" next to 0.9999
    v = fixloop.judge("protective", 0.867, 0.9999, TH, DB)
    assert "doesn't see" not in v["label"]
    # risk below -> below used to say "still flags this"
    assert "still flags" not in fixloop.judge("risk", 0.05, 0.01, TH, DB)["label"]
    # an improvement that only reaches the review band never says "no longer flags" / "now sees"
    assert fixloop.judge("risk", 0.99, 0.70 - 0.0001, TH, DB)["label"] != "Rune no longer flags this with your wording"
    assert fixloop.judge("protective", 0.01, 0.50, TH, DB)["label"] != "Rune now sees this protection"


def test_2_numbers_in_labels_come_from_the_row():
    assert fixloop.judge("risk", 0.8808, 0.0675, Thresholds(0.05, 0.06, 0.5, 0.95), DB)["label"] == \
        "Score fell (0.88 → 0.07) but is still in the review band"
    assert fixloop.judge("risk", 0.6123, 0.4011, TH, DB)["label"] == \
        "Score fell (0.61 → 0.40) but is still in the review band"


def test_2_mid_band_moves_the_wrong_way_are_said_plainly():
    # not in the label table: a big move the wrong way inside the review band
    assert fixloop.judge("risk", 0.35, 0.65, TH, DB)["label"] == \
        "Score rose (0.35 → 0.65) and is still in the review band"
    assert fixloop.judge("protective", 0.65, 0.35, TH, DB)["label"] == \
        "Score fell (0.65 → 0.35) and is still in the review band"
    assert fixloop.judge("protective", 0.50, 0.55, TH, DB)["label"] == "Still in the review band"


def test_1_borderline_carries_its_direction():
    wrong = fixloop.judge("risk", 0.9526, 0.989, Thresholds(0.15, 0.3, 0.5, 0.96), DB)   # the live msdirect pair
    assert wrong["verdict"] == "borderline" and wrong["direction"] == "worse"
    right = fixloop.judge("protective", 0.28, 0.31, TH, DB)
    assert right["verdict"] == "borderline" and right["direction"] == "better"
    assert fixloop.judge("risk", 0.5, 0.45, TH, DB)["direction"] is None          # no band move


# ================================================================ #1 / #9 BENCHMARK wording and the 15 / 2 split

def test_1_benchmark_wording_and_split():
    from eval import report
    md = report.build()
    fl = json.loads((ROOT / "eval/results/fixloop_live.json").read_text())
    s = fl["summary"]
    assert "borderline (band moved either way, within run-to-run noise)" in md
    assert "right way, but within run-to-run noise" not in md
    assert "deliberately weak (no-op) wording" in md and "deliberately empty" not in md
    assert f"**{s['deepseek_n']} with DeepSeek's counter-wording**" in md
    assert f"**{s['weak_wording_n']} with a deliberately weak (no-op) wording**" in md
    assert s["deepseek_n"] + s["weak_wording_n"] == s["n_previewed"]
    # server time is the sum of both calls; side effects carry the jitter caveat with the rate
    assert "the **sum** of both calls' server time" in md
    assert f"{s['total_side_effects']} of {s['non_target_checks']} non-target" in md
    assert "run-to-run jitter on other checks" in md
    rows = [l for l in md.splitlines() if l.startswith("| improved (band moves")]
    ds = s["verdict_counts_by_source"]["deepseek_counter_wording"]
    wk = s["verdict_counts_by_source"]["weak_wording"]
    assert rows == [f"| improved (band moves the right way, ≥ deadband) | {ds['improved']} | {wk['improved']} | "
                    f"{s['verdict_counts']['improved']} |"]


def test_relabel_keeps_every_verdict_and_fixes_the_labels(monkeypatch):
    monkeypatch.undo()                     # the shipped thresholds, not the test ones
    from eval import fixloop_live
    fl = json.loads((ROOT / "eval/results/fixloop_live.json").read_text())
    before = [(p["sample"], p["check"], p["verdict"]) for p in fl["pairs"]]
    again = fixloop_live.relabel(json.loads(json.dumps(fl)))
    assert [(p["sample"], p["check"], p["verdict"]) for p in again["pairs"]] == before
    # the saved file already holds the current labels (re-labelling is idempotent)
    assert [p["label"] for p in again["pairs"]] == [p["label"] for p in fl["pairs"]]
    labels = {(p["sample"], p["check"], p["p_before"]): p["label"] for p in fl["pairs"]}
    assert labels[("tickets", "CUAD_NOTICE_PERIOD_TO_TERMINATE_RENEWAL", 0.867)] == "Rune already sees this protection"
    assert labels[("operaltd", "CUAD_UNCAPPED_LIABILITY", 0.8808)].startswith("Score fell (0.88 → 0.07)")
    s = fl["summary"]
    assert s["non_target_checks"] == s["n_previewed"] * 15 and s["side_effect_rate"] == round(
        s["total_side_effects"] / s["non_target_checks"], 4)


# ================================================================ #3 side effects split by polarity

def test_3_side_effect_text_split_by_polarity():
    kill = {"name": "Kill fee if the client cancels early", "polarity": "protective"}
    nc = {"name": "Non-Compete", "polarity": "risk"}
    assert fixloop.side_effect_text([kill]) == "This wording may weaken protection: Kill fee if the client cancels early"
    assert fixloop.side_effect_text([nc]) == "This wording may add risk: Non-Compete"
    assert fixloop.side_effect_text([kill, nc]) == \
        "This wording may add risk: Non-Compete; may weaken protection: Kill fee if the client cancels early"
    assert fixloop.side_effect_text([]) is None
    # never "introduce" for a protection that dropped
    assert "introduce" not in fixloop.side_effect_text([kill])


# ================================================================ #4 plan_system2 keeps v1 and v2 section ids apart

def test_4_shifted_but_unchanged_clause_is_reused():
    quote = "Provider is liable for all direct and indirect damages."
    v1 = {"sections": _sections("1. TERM. One year.", "2. LIABILITY. " + quote)}
    v2 = {"sections": _sections("1. TERM. One year.", "1A. NEW CLAUSE. Client pays within 30 days.",
                                "2. LIABILITY. " + quote)}
    td = diff.text_diff(v1, v2)
    assert any(ch["v1_section"] is None and ch["v2_section"] == "S002" for ch in td["changes"])
    v1_rows = {"CUAD_UNCAPPED_LIABILITY": {"p": 0.5, "present": True, "quote": quote, "true_section": "S002"}}
    rerun, reused, why, qcs = diff.plan_system2([_c("CUAD_UNCAPPED_LIABILITY")], {"CUAD_UNCAPPED_LIABILITY": 0.45},
                                                v1_rows, v2["sections"], lambda cid: TH, DB, td)
    assert not rerun and why["CUAD_UNCAPPED_LIABILITY"] == "reused:quote_unchanged"
    assert qcs["CUAD_UNCAPPED_LIABILITY"].true_section == "S003"          # re-located in v2


def test_4_duplicate_quote_binding_to_an_edited_v2_section_is_rerun():
    q = "Duplicate quote text here."
    v1 = {"sections": _sections("1. INTRO. Nothing here.", "2. LIABILITY. " + q)}
    v2 = {"sections": _sections("1. INTRO. Edited: " + q, "2. LIABILITY. " + q)}
    td = diff.text_diff(v1, v2)
    assert check_quote(q, None, v2["sections"]).true_section == "S001"   # first match is the edited section
    v1_rows = {"CUAD_UNCAPPED_LIABILITY": {"p": 0.5, "present": True, "quote": q, "true_section": "S002"}}
    rerun, reused, why, _ = diff.plan_system2([_c("CUAD_UNCAPPED_LIABILITY")], {"CUAD_UNCAPPED_LIABILITY": 0.45},
                                              v1_rows, v2["sections"], lambda cid: TH, DB, td)
    assert [c.id for c in rerun] == ["CUAD_UNCAPPED_LIABILITY"] and not reused
    assert why["CUAD_UNCAPPED_LIABILITY"] == "clause_edited"


# ================================================================ #5 add next to the verified quote's section

def test_5_exact_quote_without_offsets_adds_in_its_verified_section():
    doc = {"sections": _sections("1. INTRO.", "2. LIABILITY. Provider is liable for everything."),
           "text": "x"}
    row = {"quote": "Provider is liable for everything.", "quote_status": "verified", "quote_approx": False,
           "true_section": "S002", "quote_start": None, "quote_end": None, "hint": ["S001"]}
    cand = fixloop.build_candidate(doc, row, "Liability is capped at the fees paid.")
    assert cand["mode"] == "add" and cand["section_id"] == "S002"
    # an approx quote still uses Rune's hint (its true_section isn't trusted as the clause)
    cand2 = fixloop.build_candidate(doc, {**row, "quote_approx": True, "quote_status": "approx"}, "W.")
    assert cand2["section_id"] == "S001"


# ================================================================ #6 sample previews with a key present

def test_6_sample_preview_with_a_key_serves_recorded_or_live_only(monkeypatch, tmp_path):
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-not-a-real-key")
    monkeypatch.delenv("REPLAY_ONLY", raising=False)
    from app import main
    c = TestClient(main.app)
    p = tmp_path / "previews.json"
    p.write_text(json.dumps({"tickets/CUAD_UNCAPPED_LIABILITY": {"verdict": "no_change", "label": "x"}}))
    monkeypatch.setattr(fixloop, "PREVIEWS_PATH", p)
    r = c.post("/api/preview/tickets/CUAD_UNCAPPED_LIABILITY")
    assert r.status_code == 200 and r.json()["recorded_replay"] is True
    r = c.post("/api/preview/tickets/CUAD_EXCLUSIVITY")              # not recorded: clean message, not 404
    assert r.status_code == 200 and r.json()["live_only"] is True
    assert c.post("/api/preview/not-a-doc/CUAD_EXCLUSIVITY").status_code == 404   # a real live doc id still 404s


# ================================================================ #7 advice regenerated while previewing

def test_7_preview_is_not_attached_to_regenerated_advice(monkeypatch):
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-not-a-real-key")
    monkeypatch.delenv("REPLAY_ONLY", raising=False)
    from app import main
    from app.ingest import make_doc
    c = TestClient(main.app)
    doc = make_doc("1. LIABILITY. Provider is liable for all damages without limit. " * 5)
    doc["board_rows"] = {"CUAD_UNCAPPED_LIABILITY": {"id": "CUAD_UNCAPPED_LIABILITY", "polarity": "risk",
                                                     "bucket": "CONFIRMED", "p": 0.9, "hint": []}}
    doc["advice"] = {"CUAD_UNCAPPED_LIABILITY": {"counter_wording": "OLD wording."}}
    main.STORE.put(doc)

    async def fake_preview(fw, d, check, row, wording, **k):
        # negotiate finishes while Rune is scoring: new wording replaces the old
        d["advice"]["CUAD_UNCAPPED_LIABILITY"] = {"counter_wording": "NEW wording."}
        return {"verdict": "improved", "label": "l", "p_before": 0.9, "p_after": 0.1, "band_before": "high",
                "band_after": "below", "disclaimer": fixloop.DISCLAIMER}

    class NoFw:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(main, "FwClient", lambda *a, **k: NoFw())
    monkeypatch.setattr(main.fixloop, "preview", fake_preview)
    r = c.post(f"/api/preview/{doc['doc_id']}/CUAD_UNCAPPED_LIABILITY")
    assert r.status_code == 200
    assert "preview" not in doc["advice"]["CUAD_UNCAPPED_LIABILITY"]       # the old preview isn't cited for NEW


# ================================================================ #8 redline copy and \r

def test_8_truncation_warning_points_below_and_cr_is_normalised():
    e = {"check_name": "Uncapped Liability", "section": "S007", "bucket": "CONFIRMED", "original": None,
         "counter_wording": "A\r\nB\rC", "rationale": "r", "truncated": True}
    xml = zipfile.ZipFile(io.BytesIO(redline.build_docx([e]))).read("word/document.xml").decode()
    assert "The generated text below was cut short" in xml and "above was cut short" not in xml
    assert xml.index("cut short") < xml.index("<w:ins")
    assert "\r" not in xml and xml.count("<w:br/>") >= 2


# ================================================================ #10 numbers edge cases

def test_10_numbers_edge_cases():
    assert not numbers.period_in_quote("total", "The total fee is $50 per hour.")
    assert numbers.period_in_quote("total", "a total fee of $12,000")
    assert numbers.non_usd_in_quote("The fee is SGD 5,000 total.")
    assert numbers.non_usd_in_quote("HKD 20,000 per month")
    # dual currency with explicit USD: the US amount verifies, the C$ one never does
    q = "$5,000 USD (approx. C$6,800)"
    assert not numbers.non_usd_in_quote(q)
    assert numbers.money_in_quote(5000, q) and not numbers.money_in_quote(6800, q)
    assert not numbers.money_in_quote(5000, "C$5,000")


# ================================================================ #11 headings without a colon

def test_11_markdown_headings_without_colon():
    assert negotiate.parse_parts("## EXPLANATION\nFoo.\n## COUNTER-WORDING\nBar.\n## EMAIL\nBaz.") == \
        {"explanation": "Foo.", "counter_wording": "Bar.", "email": "Baz."}
    # a label word inside a sentence is not a heading
    assert negotiate.parse_parts("EXPLANATION: See the EMAIL below.\nCOUNTER-WORDING: x\nEMAIL: y")["explanation"] == \
        "See the EMAIL below."


# ================================================================ #12 .docx preview line

def test_12_docx_preview_line_shows_bands_and_straight_apostrophe():
    e = {"check_name": "Uncapped Liability", "section": "S007", "bucket": "CONFIRMED", "original": "old",
         "counter_wording": "new", "rationale": "r",
         "preview": {"verdict": "improved", "p_before": 0.99, "p_after": 0.5, "band_before": "high",
                     "band_after": "mid"}}
    xml = zipfile.ZipFile(io.BytesIO(redline.build_docx([e]))).read("word/document.xml").decode()
    assert "Rune preview: high band → review band, p 0.99 → 0.5 (improved)." in xml
    assert "Rune&apos;s preview" in xml or "Rune's preview" in xml
    assert "Rune’s" not in xml
    assert redline.PREVIEW_DISCLAIMER == fixloop.DISCLAIMER


# ================================================================ product name: one constant

def test_product_name_lives_in_one_constant(monkeypatch):
    assert config.PRODUCT_NAME == "Counterline" and config.PRODUCT_DESCRIPTION == "contract stress-tester"
    assert redline.AUTHOR == config.PRODUCT_NAME
    xml = zipfile.ZipFile(io.BytesIO(redline.build_docx([{"check_name": "x", "counter_wording": "y"}])))
    assert f"<dc:creator>{config.PRODUCT_NAME}</dc:creator>" in xml.read("docProps/core.xml").decode()
    monkeypatch.setenv("REPLAY_ONLY", "1")
    from app import main
    h = TestClient(main.app).get("/health").json()
    assert h["product"] == config.PRODUCT_NAME and main.app.title.startswith(config.PRODUCT_NAME)
    # the name is typed nowhere else in app/ or static/ (a late rename is one line)
    for p in [*(ROOT / "app").glob("*.py"), *(ROOT / "static").glob("*.*")]:
        if p.name != "config.py":
            assert config.PRODUCT_NAME not in p.read_text(), p
