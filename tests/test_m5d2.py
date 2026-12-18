"""M5d.2: preview thresholds, why_it_matters plain sentences, review nits. All offline, $0."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import checks as checks_mod, fixloop
from tests.test_m5c import _install_fw, _probs, _setup_doc, live_client  # noqa: F401 (fixture)

ROOT = Path(__file__).resolve().parent.parent
REPLAYS = ROOT / "samples" / "replays"


@pytest.fixture
def replay_client(monkeypatch):
    monkeypatch.setenv("REPLAY_ONLY", "1")
    from app import main
    return TestClient(main.app)


# ================================================================ #1 preview thresholds

def test_preview_response_carries_the_check_thresholds(live_client, monkeypatch):
    c, main = live_client
    wording = "Each party's total liability shall not exceed the fees paid in the prior 12 months."
    doc = _setup_doc(main, wording)
    fixloop.clear_cache()
    _install_fw(monkeypatch, main, _probs(CUAD_UNCAPPED_LIABILITY=0.9), _probs(CUAD_UNCAPPED_LIABILITY=0.2), wording)
    r = c.post(f"/api/preview/{doc['doc_id']}/CUAD_UNCAPPED_LIABILITY")
    assert r.status_code == 200, r.text
    th = json.loads((ROOT / "app/thresholds.json").read_text())["per_check"]["CUAD_UNCAPPED_LIABILITY"]
    assert r.json()["thresholds"] == {"t_lo": th["T_lo"], "t_hi": th["T_hi"]} == {"t_lo": 0.06, "t_hi": 0.881}


def test_thresholds_for_check_default_and_none(monkeypatch):
    assert fixloop.thresholds_for_check("CUAD_UNCAPPED_LIABILITY") == {"t_lo": 0.06, "t_hi": 0.881}
    assert fixloop.thresholds_for_check("FRN_PAYMENT_TERMS") == {"t_lo": 0.3, "t_hi": 0.7}
    # no per-check entry: the default is used
    monkeypatch.setattr(fixloop.th, "load", lambda: {"default": {"T_lo": 0.3, "T_hi": 0.7}, "per_check": {}})
    assert fixloop.thresholds_for_check("SOMETHING_ELSE") == {"t_lo": 0.3, "t_hi": 0.7}
    # no entry and no default: null
    monkeypatch.setattr(fixloop.th, "load", lambda: {"per_check": {}})
    assert fixloop.thresholds_for_check("SOMETHING_ELSE") is None


def test_recorded_previews_carry_the_thresholds_from_thresholds_json(replay_client):
    per = json.loads((ROOT / "app/thresholds.json").read_text())["per_check"]
    data = json.loads((REPLAYS / "previews.json").read_text())
    assert len(data) == 3
    for key, rec in data.items():
        t = per[rec["check_id"]]
        assert rec["thresholds"] == {"t_lo": t["T_lo"], "t_hi": t["T_hi"]}, key
        sid, cid = key.split("/")
        served = replay_client.post(f"/api/preview/{sid}/{cid}").json()
        assert served["thresholds"] == rec["thresholds"] and served["recorded_replay"] is True


def test_api_doc_documents_the_preview_thresholds():
    doc = (ROOT / "docs/API.md").read_text()
    assert '"thresholds": {"t_lo": 0.06, "t_hi": 0.881}' in doc
    assert "**`thresholds`**" in doc and "`null` when the check has no entry" in doc


# ================================================================ #2 why_it_matters plain sentences

def test_no_why_it_matters_has_an_em_dash():
    for c in checks_mod.all_checks():
        assert "—" not in c.why_it_matters, c.id
        assert c.why_it_matters.strip()


def test_every_why_it_matters_in_the_replays_matches_checks_yaml():
    by_id = {c.id: c.why_it_matters for c in checks_mod.all_checks()}
    seen = set()
    for f in sorted(REPLAYS.glob("*.jsonl")):
        for line in f.read_text().splitlines():
            ev = json.loads(line)
            if ev["event"] != "confirm":
                continue
            for cid, row in ev["data"]["rows"].items():
                assert row["why_it_matters"] == by_id[cid], (f.name, cid)
                seen.add(cid)
    assert len(seen) == 18
    # the old em-dash strings are gone from the recordings
    for f in sorted(REPLAYS.glob("*.jsonl")):
        assert "\\u2014" not in f.read_text() and "—" not in f.read_text(), f.name


def test_the_six_rewrites_keep_their_meaning():
    by_id = {c.id: c.why_it_matters for c in checks_mod.all_checks()}
    assert by_id["CUAD_IP_OWNERSHIP_ASSIGNMENT"] == (
        "If your work product becomes the client's property automatically, or before you've been paid, "
        "you lose both the asset and your leverage.")
    assert by_id["CUAD_NON_COMPETE"] == (
        "A non-compete can block you from working for other clients, sometimes years after a small project ends.")
    assert by_id["CUAD_TERMINATION_FOR_CONVENIENCE"] == (
        "If the client can cancel any time without cause, your booked revenue is not booked. "
        "(Cuts both ways. You may also want that exit.)")
    assert by_id["CUAD_RENEWAL_TERM"] == (
        "Auto-renewal can lock you in, or lock you out of a price renegotiation, unless you cancel inside the "
        "notice window.")


# ================================================================ #3 review nits

def test_replay_module_has_no_unused_lru_cache_import():
    src = (ROOT / "app/replay.py").read_text()
    assert "lru_cache" not in src


def test_speed_summarize_keeps_the_original_date_and_handles_no_rows():
    from eval import speed
    rows = json.loads((ROOT / "eval/results/speed_final.json").read_text())["rows"]
    orig = json.loads((ROOT / "eval/results/speed_final.json").read_text())["summary"]["date"]
    s = speed.summarize(rows, 10, date=orig)
    assert s["date"] == orig and s["server_s_median"] == 0.0715
    # no rows (or only errors): null medians, 0.0 spend, no exception
    for empty in ([], [{"error": "boom"}]):
        e = speed.summarize(empty, 0, date="2026-12-18")
        assert e["date"] == "2026-12-18" and e["ok"] == 0 and e["contracts"] == len(empty)
        assert e["server_s_median"] is None and e["wall_s_p90"] is None and e["to_board_s_median"] is None
        assert e["cost_usd_mean"] is None and e["chars_median"] is None and e["checks"] is None
        assert e["spend_usd"] == 0.0


def test_main_docstring_mentions_the_benchmark_keys():
    from app import main
    doc = main.__doc__
    assert '"speed_final" and "fixloop"' in doc and "null when absent" in doc
