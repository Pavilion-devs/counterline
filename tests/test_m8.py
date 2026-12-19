"""M8: three engine fixes before the demo. All offline: fakes stand in for Fireworks.

1. one warm connection to Fireworks, shared for the life of the app
2. an overall time limit on the two GLM calls in the product pipeline
3. check_diff: evidence is the verified quote's section AND Rune's hint, both versions
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import checks as checks_mod, pipeline
from app.bucket import ASK_A_LAWYER, CONFIRMED, NOT_FLAGGED, R_VERIFICATION_FAILED
from app.pipeline import analyze_stream

from tests.test_e0 import CONTRACT, FakeFw, _doc, _probs

ROOT = Path(__file__).resolve().parent.parent
REPLAYS = ROOT / "samples" / "replays"


def _c(cid):
    return checks_mod.get(cid)


def _events(text):
    out, ev = [], None
    for line in text.splitlines():
        if line.startswith("event: "):
            ev = line[7:]
        elif line.startswith("data: ") and ev:
            out.append((ev, json.loads(line[6:])))
    return out


# ================================================================ 1. one warm shared connection

def test_two_reviews_share_one_client(monkeypatch):
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-not-a-real-key")
    monkeypatch.delenv("REPLAY_ONLY", raising=False)
    from app import main
    inner = FakeFw(_probs(), ["junk", "junk"])      # numbers parse fails: fine, events still complete
    built = []

    class CountingFw:
        def __init__(self, *a, **k):
            built.append(k)

        async def post(self, *a, **k):
            return await inner.post(*a, **k)

    monkeypatch.setattr(main, "FwClient", CountingFw)
    c = TestClient(main.app)
    ids = [c.post("/api/analyze", data={"text": CONTRACT}).json()["doc_id"] for _ in range(2)]
    for doc_id in ids:
        evs = _events(c.get(f"/api/stream/{doc_id}").text)
        assert evs[-1][0] == "done", doc_id
    assert len(built) == 1                                   # both reviews, one client
    assert built[0]["keepalive_expiry"] == main.KEEPALIVE_EXPIRY_S == 180.0   # not httpx's 5 s default


def test_replay_mode_never_builds_a_client_or_warms(monkeypatch):
    monkeypatch.setenv("REPLAY_ONLY", "1")
    from app import main
    monkeypatch.setattr(main, "KEEP_WARM", True)             # even with the keep-warm loop on

    class NoClientEver:
        def __init__(self, *a, **k):
            raise AssertionError("replay mode must never build a Fireworks client")

    monkeypatch.setattr(main, "FwClient", NoClientEver)
    with TestClient(main.app) as c:
        for url, method, kw in [
            ("/api/analyze", "post", {"data": {"text": "x" * 500}}),
            ("/api/stream/tickets", "get", {}),
            ("/api/replay/tickets", "get", {}),
            ("/api/replay/nope", "get", {}),
            ("/api/negotiate/tickets/CUAD_UNCAPPED_LIABILITY", "get", {}),
            ("/api/preview/tickets/CUAD_UNCAPPED_LIABILITY", "post", {}),
            ("/api/redlines/tickets", "get", {}),
            ("/api/whatif", "post", {"json": {"fields": {}}}),
            ("/health", "get", {}),
        ]:
            r = getattr(c, method)(url, **kw)
            assert r.status_code == 200, url
        assert main._fw_client is None and main._keep_warm_task is None   # no client, no task, no network


def test_an_upload_makes_no_head_request(monkeypatch):
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-not-a-real-key")
    monkeypatch.delenv("REPLAY_ONLY", raising=False)
    from app import main
    warms = []

    class RecordFw:
        def __init__(self, *a, **k):
            pass

        async def warm(self):
            warms.append(1)

    monkeypatch.setattr(main, "FwClient", RecordFw)
    c = TestClient(main.app)
    t0 = time.monotonic()
    r = c.post("/api/analyze", data={"text": CONTRACT})
    assert r.status_code == 200 and r.json()["mode"] == "live"
    assert warms == []                          # the upload itself fires no HEAD, and is not delayed
    assert main._fw_client is None              # no client is built just by uploading
    assert time.monotonic() - t0 < 5.0


def test_keep_warm_loop_warms_at_startup_and_shuts_down_cleanly(monkeypatch):
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-not-a-real-key")
    monkeypatch.delenv("REPLAY_ONLY", raising=False)
    from app import main
    monkeypatch.setattr(main, "KEEP_WARM", True)
    monkeypatch.setattr(main, "KEEP_WARM_EVERY_S", 0.05)
    warms, closed = [], []

    class LoopFw:
        def __init__(self, *a, **k):
            pass

        async def warm(self):
            warms.append(1)

        async def aclose(self):
            closed.append(1)

    monkeypatch.setattr(main, "FwClient", LoopFw)
    with TestClient(main.app) as c:
        assert c.get("/health").status_code == 200
        assert main._fw_client is not None            # built by the loop's first HEAD
        task = main._keep_warm_task
        assert task is not None and not task.done()  # one task, running
        n = len(warms)
        time.sleep(0.25)                             # the loop fires again every 0.05 s
        assert len(warms) > n
    assert main._keep_warm_task is None and main._fw_client is None
    assert task.cancelled() or task.done()           # cancelled on shutdown, awaited, nothing left
    assert closed == [1]                             # the shared client was closed


def test_a_warm_failure_doesnt_stop_the_loop(monkeypatch):
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-not-a-real-key")
    monkeypatch.delenv("REPLAY_ONLY", raising=False)
    from app import main
    monkeypatch.setattr(main, "KEEP_WARM", True)
    monkeypatch.setattr(main, "KEEP_WARM_EVERY_S", 0.05)
    warms = []

    class BoomFw:
        def __init__(self, *a, **k):
            pass

        async def warm(self):
            warms.append(1)
            raise RuntimeError("no route to host")   # every HEAD fails

        async def aclose(self):
            pass

    monkeypatch.setattr(main, "FwClient", BoomFw)
    with TestClient(main.app):
        assert main._fw_client is not None and main._keep_warm_task is not None
        time.sleep(0.25)
        assert len(warms) >= 3                       # the loop survived every failure


# ================================================================ 2. GLM time limits

def test_glm_timeout_takes_the_existing_failure_path():
    """A GLM call that never answers: the board still lands, then system2_error,
    confirm (those checks ASK_A_LAWYER / verification_failed), numbers (error),
    done. Fast, because the limit is short."""
    fw = FakeFw(_probs(CUAD_GOVERNING_LAW=0.99), [], delays={"glm": 5.0})
    t0 = time.monotonic()

    async def run():
        return [e async for e in analyze_stream(fw, _doc(), glm_limit_s=0.2)]
    evs = asyncio.run(run())
    assert time.monotonic() - t0 < 3.0                       # the limit bounded the wait, not 5 s x 2
    names = [e["event"] for e in evs]
    assert names == ["meta", "board", "hints", "system2_error", "confirm", "numbers", "done"]
    assert "timed out after 0.2 s" in evs[3]["data"]["message"]      # system2_error
    row = evs[4]["data"]["rows"]["CUAD_GOVERNING_LAW"]
    assert row["bucket"] == ASK_A_LAWYER and row["reason"] == R_VERIFICATION_FAILED
    nums = evs[5]["data"]                                    # same shape as any numbers error
    assert nums["status"] == "error" and "timed out after 0.2 s" in nums["message"]
    assert {"fields", "scope", "computed", "timings", "cost_usd"} <= set(nums)
    assert fw.glm_cancelled                                  # the pending request was cancelled
    assert any("system2" in e for e in evs[-1]["data"]["errors"])


def test_the_limit_is_a_pipeline_constant_not_a_client_default():
    assert pipeline.GLM_LIMIT_S == 45.0                      # retries included, product pipeline only
    import inspect
    from app import fw as fw_mod
    assert inspect.signature(fw_mod.FwClient.__init__).parameters["timeout"].default == 300.0
    assert "glm_limit_s" not in inspect.signature(fw_mod.FwClient.__init__).parameters
    assert (ROOT / "eval/run.py").read_text().count("glm_limit_s=None") == 1   # benchmark: unchanged


def test_the_timeout_message_is_safe_without_a_limit():
    assert pipeline._timeout_msg(45.0) == "timed out after 45 s (retries included)"
    assert pipeline._timeout_msg(0.2) == "timed out after 0.2 s (retries included)"
    assert pipeline._timeout_msg(None) == "timed out"
    # end to end: a GLM call that raises TimeoutError while no limit is set still
    # takes the failure path, and the message never crashes on the missing limit
    fw = FakeFw(_probs(CUAD_GOVERNING_LAW=0.99), [TimeoutError(), TimeoutError()])

    async def run():
        return [e async for e in analyze_stream(fw, _doc(), glm_limit_s=None)]
    evs = asyncio.run(run())
    names = [e["event"] for e in evs]
    assert names == ["meta", "board", "hints", "system2_error", "confirm", "numbers", "done"]
    assert evs[3]["data"]["message"] == "system2: timed out"
    assert evs[5]["data"]["status"] == "error" and evs[5]["data"]["message"] == "timed out"


# ================================================================ 3. check_diff evidence

def _changed_td(*pairs):
    return {"changes": [{"op": "changed", "v1_section": a, "v2_section": b,
                         "v1_text": "x", "v2_text": "y", "words": []} for a, b in pairs],
            "stats": {"equal": 5, "changed": len(pairs), "added": 0, "removed": 0, "moved_ids": 0},
            "identical": False}


def test_edit_in_the_hinted_section_counts_even_when_the_quote_sits_elsewhere():
    """The live M8 case: the verified quote was located in S003, Rune's top hint said
    S002, and the edit was in S002. One section per version called it 'Not from the
    edit' and dropped it from the fixed count."""
    from app import diff
    cs = [_c("FRN_IP_BEFORE_PAYMENT")]
    v1 = {"FRN_IP_BEFORE_PAYMENT": {"bucket": ASK_A_LAWYER, "p": 0.74, "polarity": "risk",
                                    "quote_status": "verified", "true_section": "S003", "hint": ["S002"]}}
    v2 = {"FRN_IP_BEFORE_PAYMENT": {"bucket": NOT_FLAGGED, "p": 0.0, "polarity": "risk",
                                    "quote_status": None, "true_section": None, "hint": []}}
    rows = diff.check_diff(cs, v1, v2, 0.162, _changed_td(("S002", "S002")))
    r = rows[0]
    assert r["edit_touched_clause"] is True
    assert r["badge"] is None                          # no "not from the edit" badge
    assert r["status"] == diff.FIXED                   # and it counts as fixed
    assert diff.summary(rows)["untouched_flips"] == 0


def test_flip_with_a_verified_quote_in_unchanged_text_is_still_model_variation():
    """The other live case (must not break): the edit added a kill fee in S005 and
    'IP transfers before payment' moved anyway. Its verified quote sits in S004,
    unedited: 'Not from the edit' is still right."""
    from app import diff
    cs = [_c("FRN_IP_BEFORE_PAYMENT")]
    v1 = {"FRN_IP_BEFORE_PAYMENT": {"bucket": NOT_FLAGGED, "p": 0.02, "polarity": "risk",
                                    "quote_status": "verified", "true_section": "S004", "hint": ["S004"]}}
    v2 = {"FRN_IP_BEFORE_PAYMENT": {"bucket": CONFIRMED, "p": 0.47, "polarity": "risk",
                                    "quote_status": "verified", "true_section": "S004", "hint": ["S004"]}}
    rows = diff.check_diff(cs, v1, v2, 0.162, _changed_td(("S005", "S005")))
    r = rows[0]
    assert r["edit_touched_clause"] is False and r["badge"] == diff.UNTOUCHED
    assert diff.summary(rows)["untouched_flips"] == 1


def test_no_verified_quote_and_no_edited_evidence_is_unknown_not_untouched():
    """Only a hint (no verified quote), and it points at unedited text: unknown.
    Unknown never wears the badge and is never dropped from the fixed count."""
    from app import diff
    cs = [_c("FRN_IP_BEFORE_PAYMENT")]
    v1 = {"FRN_IP_BEFORE_PAYMENT": {"bucket": ASK_A_LAWYER, "p": 0.8, "polarity": "risk",
                                    "quote_status": None, "true_section": None, "hint": ["S004"]}}
    v2 = {"FRN_IP_BEFORE_PAYMENT": {"bucket": NOT_FLAGGED, "p": 0.05, "polarity": "risk",
                                    "quote_status": None, "true_section": None, "hint": []}}
    rows = diff.check_diff(cs, v1, v2, 0.162, _changed_td(("S005", "S005")))
    r = rows[0]
    assert r["edit_touched_clause"] is None and r["badge"] is None
    assert r["status"] == diff.FIXED and diff.summary(rows)["fixed"] == 1


def test_identical_texts_stay_untouched():
    from app import diff
    cs = [_c("FRN_IP_BEFORE_PAYMENT")]
    v1 = {"FRN_IP_BEFORE_PAYMENT": {"bucket": CONFIRMED, "p": 0.9, "polarity": "risk", "hint": ["S004"]}}
    v2 = {"FRN_IP_BEFORE_PAYMENT": {"bucket": NOT_FLAGGED, "p": 0.2, "polarity": "risk", "hint": ["S004"]}}
    rows = diff.check_diff(cs, v1, v2, 0.162, {"changes": [], "stats": {}, "identical": True})
    assert rows[0]["edit_touched_clause"] is False and rows[0]["badge"] == diff.UNTOUCHED


def test_recorded_tickets_v2_diff_result_is_unchanged():
    """The recorded Tickets.com v1 -> v2 result must not move: 2 fixed, 0 new,
    16 unchanged (and the same flip / borderline / untouched counts)."""
    from app import diff

    def evs(name):
        return {e["event"]: e["data"] for e in map(json.loads, open(REPLAYS / f"{name}.jsonl"))}
    v1, v2 = evs("tickets"), evs("tickets_v2")
    rows = diff.check_diff(checks_mod.all_checks(), v1["confirm"]["rows"], v2["confirm"]["rows"],
                           diff.deadband()["value"], v2["text_diff"])
    assert diff.summary(rows) == v2["diff"]["summary"] == {
        "fixed": 2, "newly_added": 0, "unchanged": 16,
        "bucket_flips": 2, "borderline": 0, "untouched_flips": 0}
    by_id = {r["id"]: r for r in rows}
    # both flips come from the edit and carry no "not from the edit" badge
    assert [r["id"] for r in rows if r["bucket_flip"]] == ["CUAD_CAP_ON_LIABILITY", "CUAD_UNCAPPED_LIABILITY"]
    assert all(by_id[cid]["edit_touched_clause"] is True and by_id[cid]["badge"] is None
               for cid in ("CUAD_CAP_ON_LIABILITY", "CUAD_UNCAPPED_LIABILITY"))
    # a row with no verified quote and no edited hint is now unknown (None), not False
    assert by_id["FRN_PAYMENT_TERMS"]["edit_touched_clause"] is None
    # the kill fee's verified quote sits in the unedited S004: still False
    assert by_id["FRN_KILL_FEE"]["edit_touched_clause"] is False
