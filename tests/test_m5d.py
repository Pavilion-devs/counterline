"""M5d engine closeout: replay coverage for every engine feature, no raw 404/409 in
replay mode, recordings in the current schema and badged, the end-to-end replay run,
docs/API.md coverage, and the re-measured speed file. All offline."""
from __future__ import annotations

import io
import json
import re
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import checks as checks_mod, config, numbers, pipeline, replay

ROOT = Path(__file__).resolve().parent.parent
REPLAYS = ROOT / "samples" / "replays"
SAMPLES = ["tickets", "operaltd", "msdirect"]


def _events(text: str) -> list[tuple[str, dict]]:
    out, ev = [], None
    for line in text.splitlines():
        if line.startswith("event: "):
            ev = line[7:]
        elif line.startswith("data: ") and ev:
            out.append((ev, json.loads(line[6:])))
            ev = None
    return out


def _jsonl(name):
    return [json.loads(l) for l in (REPLAYS / f"{name}.jsonl").read_text().splitlines() if l.strip()]


@pytest.fixture
def replay_client(monkeypatch):
    monkeypatch.setenv("REPLAY_ONLY", "1")
    from app import main
    return TestClient(main.app)


@pytest.fixture
def key_client(monkeypatch):
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-not-a-real-key")
    monkeypatch.delenv("REPLAY_ONLY", raising=False)
    from app import main
    return TestClient(main.app)


# ================================================================ recordings: current schema + badge

def _current_row_keys() -> set[str]:
    c = checks_mod.get("CUAD_UNCAPPED_LIABILITY")
    return set(pipeline._row(c, 0.5, {}, None, None))


@pytest.mark.parametrize("name", SAMPLES + ["tickets_v2"])
def test_recorded_streams_are_in_the_current_schema_and_badged(name):
    evs = _jsonl(name)
    names = [e["event"] for e in evs]
    expected = (["meta", "text_diff", "board", "hints", "confirm", "diff", "numbers", "done"] if name == "tickets_v2"
                else ["meta", "board", "hints", "confirm", "numbers", "done"])
    assert names == expected
    d = {e["event"]: e["data"] for e in evs}
    assert d["meta"]["replay"]["badge"] == "RECORDED REPLAY" and d["meta"]["replay"]["product"] == config.PRODUCT_NAME
    assert d["meta"]["sample"] == name
    assert len(d["board"]["checks"]) == 18
    # every confirm row has exactly the keys the code emits today (re-record if this fails)
    for row in d["confirm"]["rows"].values():
        assert set(row) - {"system2", "system2_why"} == _current_row_keys()
    assert set(d["numbers"]) >= {"status", "fields", "scope", "computed", "timings", "cost_usd"}
    if name == "tickets_v2":
        assert d["meta"]["replay"]["v1"] == "tickets" and "changed_vs_v1" in d["numbers"]
        assert d["text_diff"]["stats"]["changed"] >= 1 and {"summary", "checks", "deadband"} <= set(d["diff"])


def test_recorded_advice_previews_and_docx_are_badged():
    neg = json.loads((REPLAYS / "negotiate.json").read_text())
    pv = json.loads((REPLAYS / "previews.json").read_text())
    man = json.loads((REPLAYS / "manifest.json").read_text())
    assert 2 <= len(neg) <= 3 and set(pv) == set(neg)
    for key, rec in neg.items():
        names = [e["event"] for e in rec["events"]]
        assert names[0] == "meta" and names[-1] == "done" and "delta" in names
        assert rec["events"][0]["data"]["badge"] == "RECORDED REPLAY" and rec["badge"] == "RECORDED REPLAY"
        assert rec["events"][-1]["data"]["parts"]["counter_wording"]
    for key, rec in pv.items():
        assert rec["badge"] == "RECORDED REPLAY" and rec["recorded_replay"] is True
        assert rec["disclaimer"].startswith("Rune's preview score with this wording")
    # one improved, one no_change and the msdirect "worse" case
    assert sorted(r["verdict"] for r in pv.values()) == ["improved", "no_change", "worse"]
    assert pv["msdirect/CUAD_UNCAPPED_LIABILITY"]["verdict"] == "worse"
    assert man["badge"] == "RECORDED REPLAY" and man["product"] == config.PRODUCT_NAME
    for s in SAMPLES:
        assert man["samples"][s]["redlines"] is True
        xml = zipfile.ZipFile(REPLAYS / "redlines" / f"{s}.docx").read("word/document.xml").decode()
        assert "RECORDED REPLAY" in xml and "<w:ins " in xml
    # the recorded advice is the advice for a flagged row of the same recorded board
    from app import negotiate
    for key in neg:
        sample, cid = key.split("/")
        rows = {e["event"]: e["data"] for e in _jsonl(sample)}["confirm"]["rows"]
        assert negotiate.eligible(rows[cid])


# ================================================================ endpoints in replay mode

def test_every_endpoint_answers_without_a_key_and_never_raw_404_409(replay_client):
    c = replay_client
    calls = [
        c.get("/health"), c.get("/api/samples"), c.get("/api/benchmark"),
        c.post("/api/analyze", data={"text": "x" * 500}),
        c.get("/api/replay/tickets"), c.get("/api/replay/tickets_v2"), c.get("/api/replay/nope"),
        c.get("/api/stream/tickets"), c.get("/api/stream/nope"),
        c.get("/api/negotiate/msdirect/CUAD_UNCAPPED_LIABILITY"), c.get("/api/negotiate/msdirect/NOPE"),
        c.get("/api/negotiate/nope/CUAD_UNCAPPED_LIABILITY"),
        c.post("/api/preview/msdirect/CUAD_UNCAPPED_LIABILITY"), c.post("/api/preview/nope/NOPE"),
        c.post("/api/preview/tickets/CUAD_UNCAPPED_LIABILITY", json={"wording": "mine"}),
        c.get("/api/redlines/operaltd"), c.get("/api/redlines/nope"),
        c.post("/api/whatif", json={"fields": {}}),
    ]
    assert all(r.status_code == 200 for r in calls), [(r.url, r.status_code) for r in calls]


def test_replay_streams_and_live_only_events(replay_client):
    c = replay_client
    v2 = dict(_events(c.get("/api/replay/tickets_v2").text))
    assert v2["meta"]["replay"]["sample_id"] == "tickets_v2" and "diff" in v2
    assert _events(c.get("/api/stream/nope").text) == [
        ("live_only", {"available": False, "live_only": True, "message": replay.NOT_RECORDED})]
    neg = _events(c.get("/api/negotiate/msdirect/CUAD_UNCAPPED_LIABILITY").text)
    rec = json.loads((REPLAYS / "negotiate.json").read_text())["msdirect/CUAD_UNCAPPED_LIABILITY"]["events"]
    assert neg == [(e["event"], e["data"]) for e in rec]                 # served unmodified
    pv = c.post("/api/preview/msdirect/CUAD_UNCAPPED_LIABILITY").json()
    assert pv["verdict"] == "worse" and pv["badge"] == "RECORDED REPLAY"
    d = c.get("/api/redlines/operaltd")
    assert d.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert d.content == (REPLAYS / "redlines" / "operaltd.docx").read_bytes()
    assert c.get("/api/redlines/nope").json()["live_only"] is True
    samples = {s["id"]: s for s in c.get("/api/samples").json()}
    assert samples["tickets"]["replay"]["v2"] == "tickets_v2"
    assert samples["msdirect"]["replay"]["previews"] == ["CUAD_UNCAPPED_LIABILITY"]


def test_sample_ids_serve_recordings_even_with_a_key(key_client):
    c = key_client
    assert [e for e, _ in _events(c.get("/api/stream/tickets").text)][0] == "meta"
    assert [e for e, _ in _events(c.get("/api/negotiate/tickets/CUAD_UNCAPPED_LIABILITY").text)][-1] == "done"
    assert c.get("/api/redlines/tickets").content[:2] == b"PK"
    # a real (unknown) live doc id still gets the honest live-mode errors
    assert c.get("/api/stream/not-a-doc").status_code == 404
    assert c.get("/api/redlines/not-a-doc").status_code == 404


# ================================================================ end-to-end replay run

def test_e2e_replay_run_passes_with_no_500s(monkeypatch):
    monkeypatch.setenv("REPLAY_ONLY", "1")
    from eval import e2e
    res = e2e.run_replay()
    assert res["ok"] and not res["bad"], res["bad"]
    assert set(res["status_counts"]) == {"200"}
    assert set(res["samples"]) == set(SAMPLES)
    for s, r in res["samples"].items():
        assert r["badge"] == "RECORDED REPLAY" and r["events"][-1] == "done" and "numbers" in r["events"]
        assert r["previews"] and r["advice"] and r["docx_bytes"] > 0
    assert res["samples"]["tickets"]["v2"]["summary"]["fixed"] >= 1
    assert all(v in ("live_only", True) for k, v in res["probes"].items() if k.startswith("/api/"))


def test_live_e2e_evidence_file_is_cheap_and_complete():
    res = json.loads((ROOT / "eval/results/e2e_live.json").read_text())
    assert res["ok"] and res["spend_usd"] < 0.05
    st = res["steps"]
    assert st["analyze"]["events"][-1] == "done" and st["v2_diff"]["summary"]["fixed"] >= 1
    assert st["negotiate"]["parts_present"] == ["explanation", "counter_wording", "email"]
    assert st["preview"]["verdict"] in ("improved", "borderline", "no_change", "worse") and st["docx_bytes"] > 0


# ================================================================ the numbers fix caught on the tickets replay

def test_termination_notice_is_not_a_renewal_notice():
    q = ("Tickets may terminate this Agreement for any reason upon thirty (30) days' notice to MP3. com at any "
         "time prior to the expiration of sixty (60) days subsequent to the Effective Date")
    assert not numbers.context_in_quote("notice_days", q)
    assert numbers.context_in_quote("notice_days", "notice of non-renewal at least thirty (30) days before expiration")
    assert numbers.context_in_quote("notice_days", "at least 60 days before the expiration of the then-current term")
    assert numbers.context_in_quote(
        "notice_days", "for a thirty (30) day period, beginning thirty (30) days prior to the first anniversary of "
                       "this Agreement, Tickets shall have the right to renew the Agreement")


# ================================================================ docs/API.md covers everything

def test_api_doc_covers_every_endpoint_and_event():
    from app import main
    doc = (ROOT / "docs/API.md").read_text()
    for r in main.app.routes:
        path = getattr(r, "path", "")
        if path.startswith("/api/") or path == "/health":
            assert f"`{', '.join(sorted(r.methods - {'HEAD'}))} {path}`" in doc or f" {path}`" in doc, path
    src = (ROOT / "app/pipeline.py").read_text() + (ROOT / "app/main.py").read_text()
    for ev in sorted(set(re.findall(r'"event": "(\w+)"', src)) | set(re.findall(r'_sse\("(\w+)"', src))):
        assert f"`{ev}`" in doc, ev
    for state in ("loading", "error", "partial", "replay"):
        assert state in doc.lower()


# ================================================================ re-measured speed

def test_speed_final_is_saved_and_reported():
    sp = json.loads((ROOT / "eval/results/speed_final.json").read_text())["summary"]
    assert sp["ok"] == sp["contracts"] and sp["checks"] == 18 and sp["errors"] == 0
    assert 0 < sp["server_s_median"] < sp["wall_s_median"]
    md = (ROOT / "BENCHMARK.md").read_text()
    assert f"| {sp['checks']} | {sp['server_s_median']:.4f} s |" in md and "re-measured on the final code" in md
    assert f"| {sp['wall_s_median']:.3f} s |" in md            # exact medians, half-up (review M5d #5)
