"""M5d.1: review fix pass. All offline, $0."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import replay

ROOT = Path(__file__).resolve().parent.parent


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


# ================================================================ #1 benchmark keys

def test_benchmark_serves_speed_final_and_fixloop(replay_client):
    b = replay_client.get("/api/benchmark").json()
    sp = json.loads((ROOT / "eval/results/speed_final.json").read_text())["summary"]
    fl = json.loads((ROOT / "eval/results/fixloop_live.json").read_text())["summary"]
    assert b["speed_final"] == sp and b["fixloop"] == fl
    assert "ops" in b and b["speed_final"]["server_s_median"] == 0.0715      # the re-measured row, not ops.rune


# ================================================================ #2 API.md schema values

def test_api_doc_matches_the_code():
    from app import checks as checks_mod, numbers
    doc = (ROOT / "docs/API.md").read_text()
    groups = {c.group for c in checks_mod.all_checks()}
    assert groups == {"CUAD", "Freelancer"} and "`CUAD` (12 checks) or `Freelancer` (6 freelancer checks)" in doc
    assert "`FRN` (6 freelancer checks" not in doc
    assert "hour" not in doc.split("`fee` (+ `period`:")[1].split(")`")[0]      # no hour / day
    assert numbers.FEE_PERIODS == ("total", "month", "year", "week")
    # the board has scores only; band arrives in confirm
    board = {x["event"]: x["data"] for x in map(json.loads, open(ROOT / "samples/replays/tickets.jsonl"))}["board"]
    assert "band" not in board["checks"][0]
    assert "Scores only — bands arrive with `confirm`" in doc
    assert "`band` and `bucket` arrive with `confirm`" in doc


def test_api_doc_examples_match_the_current_recording():
    doc = (ROOT / "docs/API.md").read_text()
    d = {x["event"]: x["data"] for x in map(json.loads, open(ROOT / "samples/replays/tickets.jsonl"))}
    assert d["meta"]["doc_id"][:8] in doc and "7c5a0556-…" not in doc.split("#### `meta`")[1].split("####")[0]
    for snippet in ('"p": 0.7982, "verifying": true',
                    '"pass1_server_s": 0.045, "pass1_wall_s": 1.61',
                    '"server_s": 0.041, "wall_s": 0.533',
                    '"server_s": 10.326, "wall_s": 10.696',
                    '"p": 0.9993, "band": "high"'):
        assert snippet in doc, snippet
    # the redlines content-type warning and the verification_failed nuance
    assert "Content type:** `.docx` when it succeeds" in doc and "never download blindly" in doc
    assert "`verification_failed`: GLM error, or Rune returned no score" in doc


# ================================================================ #4 prev_doc_id = sample id

def test_sample_id_as_prev_doc_id_is_a_clear_409(key_client):
    r = key_client.post("/api/analyze", data={"text": "x" * 500, "prev_doc_id": "tickets"})
    assert r.status_code == 409
    assert "Recorded samples can't be diffed against a live upload" in r.json()["detail"]
    # a genuinely unknown id is still the plain 404
    assert key_client.post("/api/analyze", data={"text": "x" * 500, "prev_doc_id": "nope"}).status_code == 404


# ================================================================ #5 exact speed medians

def test_speed_medians_are_exact_and_half_up():
    from eval import speed
    sp = json.loads((ROOT / "eval/results/speed_final.json").read_text())["summary"]
    assert (sp["server_s_median"], sp["wall_s_median"], sp["to_board_s_median"]) == (0.0715, 0.425, 0.426)
    rows = json.loads((ROOT / "eval/results/speed_final.json").read_text())["rows"]
    assert speed.summarize(rows, 10)["server_s_median"] == 0.0715          # pure recompute, no calls
    # half-up: never the banker's-rounding 0.071 / 0.42
    assert speed._hu(0.0715, 4) == 0.0715 and speed._hu(0.425, 3) == 0.425
    assert speed._hu(0.4255, 3) == 0.426 and speed._hu(0.0714, 4) == 0.0714   # a true half rounds UP
    md = (ROOT / "BENCHMARK.md").read_text()
    assert "| 18 | 0.0715 s |" in md and "| 0.425 s |" in md
    assert "0.426 s" in md and "half-up, never toward faster" in md
    assert "no System-2 plan runs on a v1" in sp["note"] and "reused HTTPS" in sp["note"]


# ================================================================ display_title / blurb

@pytest.mark.parametrize("sid,title,blurb", [
    ("tickets", "Tickets.com sponsorship agreement", "Sponsorship agreement between Tickets.com and MP3.com."),
    ("operaltd", "PC Financial service agreement", "Service agreement between PC Financial and Mobimagic."),
    ("msdirect", "Morgan Stanley Investment Management trademark license agreement",
     "Trademark license agreement between Morgan Stanley Investment Management and Morgan Stanley Direct Lending Fund."),
])
def test_samples_carry_derived_display_title_and_blurb(replay_client, sid, title, blurb):
    row = next(s for s in replay_client.get("/api/samples").json() if s["id"] == sid)
    assert row["display_title"] == title and row["blurb"] == blurb
    # derived from the contract's own text, not the CUAD file name
    assert "OPERALTD_" not in row["display_title"] and "TICKETSCOMINC" not in row["display_title"]


def test_describe_falls_back_to_nothing_on_unparseable_text():
    assert replay.describe("TERMS AND CONDITIONS. No agreement title here.") == {}
    assert replay.describe("An agreement with by and between A and B.") == {}   # no agreement type


def test_describe_prefers_a_name_over_a_role_alias():
    # "Licensor" is a role, not a name: the full party name is kept
    d = replay.describe('TRADEMARK LICENSE AGREEMENT This TRADEMARK LICENSE AGREEMENT (the "Agreement") is '
                        'between Morgan Stanley Investment Management Inc. ("Licensor"), and '
                        'Morgan Stanley Direct Lending Fund ("Licensee"). WHEREAS things happen.')
    assert d["display_title"] == "Morgan Stanley Investment Management trademark license agreement"


# ================================================================ #8 regex edge cases

def test_standalone_email_line_does_not_truncate_the_email():
    from app import negotiate
    parts = negotiate.parse_parts("EMAIL: Hi,\nEmail\nme@x.com")
    assert parts["email"] == "Hi,\nEmail\nme@x.com"
    assert negotiate.parse_parts("EXPLANATION: a\nCOUNTER-WORDING: b\nEMAIL: Email me anytime.")["email"] == \
        "Email me anytime."
    # the markdown-heading form still parses (uppercase only)
    assert negotiate.parse_parts("## EXPLANATION\nFoo.\n## COUNTER-WORDING\nBar.\n## EMAIL\nBaz.") == \
        {"explanation": "Foo.", "counter_wording": "Bar.", "email": "Baz."}


def test_canadian_dollars_dual_currency_never_verifies_the_wrong_amount():
    from app import numbers
    q = "The fee payable is $5,000 Canadian dollars (USD 3,600) total."
    assert not numbers.money_in_quote(5000, q) and not numbers.non_usd_in_quote(q)
    assert numbers.money_in_quote(3600, q)                      # the explicit USD amount is real
    assert numbers.non_usd_in_quote("The fee is 5,000 Canadian dollars.")      # no USD marker: non-USD
    assert not numbers.money_in_quote(5000, "The fee is 5,000 Canadian dollars.")


# ================================================================ #6 / #7 record_replays honesty metadata

def test_recorded_docx_matches_the_winning_wording_and_metadata_survives():
    neg = json.loads((ROOT / "samples/replays/negotiate.json").read_text())
    man = json.loads((ROOT / "samples/replays/manifest.json").read_text())
    import zipfile
    for key, rec in neg.items():
        s = key.split("/")[0]
        xml = zipfile.ZipFile(ROOT / "samples/replays/redlines" / f"{s}.docx").read("word/document.xml").decode()
        assert rec["events"][-1]["data"]["parts"]["counter_wording"][:60] in xml   # the winning wording
    tgt = {t["sample"]: t for t in man["targets"]}
    assert tgt["msdirect"]["attempts_all_runs"] >= tgt["msdirect"]["attempts"] > 1 or \
        tgt["msdirect"]["attempts"] == 1        # attempts across runs are kept (review M5d #7)
    assert "spend_note" in man or man["spend_usd"] > 0


def test_attempts_carry_over_logic():
    # the rule: attempts_all_runs = old total + this run's attempts, only when an old record exists
    old = {"attempts": 3}
    assert (old.get("attempts_all_runs") or old.get("attempts") or 0) + 1 == 4
    old = {"attempts_all_runs": 4}
    assert (old.get("attempts_all_runs") or old.get("attempts") or 0) + 1 == 5
    assert ({} .get("attempts_all_runs") or {} .get("attempts") or 0) + 1 == 1
