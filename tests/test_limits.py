"""Spending limits for a public live demo. All offline: no model is called."""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app import config, limits, main
from app.fw import FwError, FwUsage
from app.limits import BUSY, HOLD_USD, SITE_LIMIT, VISITOR_LIMIT, Budget, LimitReached, visitor_of

from tests.test_e0 import CONTRACT, FakeFw, _probs
from tests.test_m8 import _events

RUNE_CALL = {"model": config.RUNE_MODEL}
CHAT = {"model": config.DEEPSEEK_MODEL, "max_tokens": 1000}


class Fw:
    """Bills 1M Rune input tokens ($0.042) per call, or fails / hangs on request."""
    def __init__(self, error=None, hang=False):
        self.error, self.hang = error, hang

    async def post(self, path, payload, headers=None, retries=4, usage=None):
        if self.hang:
            await asyncio.sleep(60)
        if self.error:
            raise self.error
        usage.add_response({"input_tokens": 1_000_000}, 0.1, 0.1)
        return {}

    async def stream_chat(self, payload, headers=None, retries=2, usage=None, timing=None):
        yield "content", "a"
        yield "content", "b"
        usage.add_response({"completion_tokens": 1_000_000}, 0.1, 0.1)


def test_off_by_default_hands_back_the_plain_client(monkeypatch):
    for name in ("LIVE_DAILY_USD", "LIVE_VISITOR_USD", "LIVE_STATE_FILE"):
        monkeypatch.delenv(name, raising=False)
    b, fw = Budget.from_env(), Fw()
    with b.job("v", fw) as got:
        assert got is fw
    b.check("v")


def test_a_typo_in_a_limit_stops_the_server(monkeypatch):
    monkeypatch.setenv("LIVE_DAILY_USD", "half a dollar")
    with pytest.raises(ValueError):
        Budget.from_env()


def test_real_cost_is_charged_and_calls_sharing_a_usage_record_are_not_counted_twice():
    b, usage = Budget(1.0, 1.0), FwUsage()

    async def go():
        with b.job("v", Fw()) as fw:
            await asyncio.gather(*(fw.post("/systemone", RUNE_CALL, usage=usage) for _ in range(5)))
    asyncio.run(go())
    assert b.spent() == pytest.approx(5 * 0.042) == b.spent("v")
    assert usage.input_tokens == 5_000_000 and usage.requests == 5       # the caller still sees every call


def test_streamed_drafts_are_charged():
    b = Budget(10.0)

    async def go():
        with b.job("v", Fw()) as fw:
            return [t async for _, t in fw.stream_chat(CHAT, usage=FwUsage(), timing={})]
    assert asyncio.run(go()) == ["a", "b"]
    assert b.spent() == pytest.approx(1.50)


def test_a_failed_call_is_free_but_one_cut_off_is_charged_at_its_worst_case():
    b = Budget(1.0)

    async def go():
        with b.job("v", Fw(error=FwError(500, "x"))) as fw:
            with pytest.raises(FwError):
                await fw.post("/systemone", RUNE_CALL)
        assert b.spent() == 0
        with b.job("v", Fw(hang=True)) as fw:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(fw.post("/chat/completions", CHAT), 0.01)
    asyncio.run(go())
    assert 0.0015 <= b.spent() < 0.0017                                   # 1,000 output tokens + a tiny prompt


def test_site_and_visitor_limits():
    b = Budget(daily_usd=0.10, visitor_usd=0.04)
    b.charge("ann", 0.04)
    with pytest.raises(LimitReached, match="one visitor"):
        b.check("ann")
    b.check("ben")                                                        # someone else is unaffected
    b.charge("ben", 0.03)
    b.charge("cat", 0.03)
    with pytest.raises(LimitReached) as e:
        b.check("dan")
    assert str(e.value) == SITE_LIMIT


def test_a_burst_cant_slip_past_before_its_costs_are_known():
    b = Budget(daily_usd=HOLD_USD * 2)
    with b.job("a", Fw()), b.job("b", Fw()):
        with pytest.raises(LimitReached):
            b.check("c")
    b.check("c")                                                          # the holds are released

    b, jobs = Budget(daily_usd=100), []
    for i in range(limits.MAX_RUNNING):
        jobs.append(b.job(str(i), Fw()))
        jobs[-1].__enter__()
    with pytest.raises(LimitReached) as e:
        b.check("one more")
    assert str(e.value) == BUSY
    jobs[0].__exit__(None, None, None)
    b.check("one more")


def test_total_survives_a_restart_and_resets_the_next_day(tmp_path, monkeypatch):
    f = tmp_path / "spend.json"
    b = Budget(1.0, 1.0, f)
    b.charge("203.0.113.9", 0.25)
    assert set(json.loads(f.read_text())) == {"day", "spent_usd"}         # no visitor address on disk
    again = Budget(1.0, 1.0, f)
    assert again.spent() == 0.25
    monkeypatch.setattr(limits, "_today", lambda: "2999-01-01")
    assert again.spent() == 0 and again.spent("203.0.113.9") == 0
    assert Budget(1.0, 1.0, f).spent() == 0
    f.write_text("not json")
    assert Budget(1.0, 1.0, f).spent() == 0


def test_visitor_address_cant_be_faked():
    assert visitor_of("10.3.245.1", ["9.9.9.9", "102.216.1.2"]) == "102.216.1.2"   # the proxy's own entry is last
    assert visitor_of("10.3.245.1", ["9.9.9.9, 102.216.1.2"]) == "102.216.1.2"
    assert visitor_of("8.8.8.8", ["1.2.3.4"]) == "8.8.8.8"                  # no proxy: ignore the header
    assert visitor_of("10.3.245.1", []) == "10.3.245.1"
    assert visitor_of(None, ["1.2.3.4"]) == "unknown"


# ---- through the app

@pytest.fixture
def live(monkeypatch):
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-not-a-real-key")
    monkeypatch.delenv("REPLAY_ONLY", raising=False)
    monkeypatch.setattr(main, "KEEP_WARM", False)
    monkeypatch.setattr(main, "_fw_client", FakeFw(_probs(), ["junk", "junk"]))
    budget = Budget(daily_usd=0.5, visitor_usd=0.1)
    monkeypatch.setattr(main, "BUDGET", budget)
    return TestClient(main.app), budget


def test_a_review_is_metered_then_refused_with_a_plain_sentence(live):
    client, budget = live
    doc = client.post("/api/analyze", data={"text": CONTRACT}).json()["doc_id"]
    events = _events(client.get(f"/api/stream/{doc}").text)
    assert events[-1][0] == "done" and budget.spent() > 0 and not budget._running

    budget.charge("testclient", 0.1)
    r = client.post("/api/analyze", data={"text": CONTRACT})
    assert (r.status_code, r.json()["detail"]) == (429, VISITOR_LIMIT)
    assert _events(client.get(f"/api/stream/{doc}").text) == [("error", {"message": VISITOR_LIMIT})]
    assert client.get("/api/stream/tickets").status_code == 200           # samples never stop working


def test_drafts_and_previews_are_refused_too(live):
    client, budget = live
    doc = client.post("/api/analyze", data={"text": CONTRACT}).json()["doc_id"]
    rows = dict(_events(client.get(f"/api/stream/{doc}").text))["confirm"]["rows"]
    cid = next(c for c, row in rows.items() if main.negotiate.eligible({**main.STORE.get(doc)["board_rows"][c]}))
    budget.charge("someone else", 0.5)
    assert _events(client.get(f"/api/negotiate/{doc}/{cid}").text)[-1] == ("error", {"message": SITE_LIMIT})
    r = client.post(f"/api/preview/{doc}/{cid}", json={"wording": "Either party may end this agreement with 30 days notice."})
    assert (r.status_code, r.json()["detail"]) == (429, SITE_LIMIT)


def test_oversized_bodies_are_refused_before_they_are_read(live):
    client, _ = live
    r = client.post("/api/analyze", content=b"x", headers={"content-length": str(50 * 1024 * 1024)})
    assert r.status_code == 413
    r = client.post("/api/analyze", content=iter([b"x"]))                 # no length given
    assert r.status_code == 411


def test_uploads_stay_in_memory(live, monkeypatch):
    client, _ = live
    seen = {}
    real = main._ingest_upload

    async def spy(upload):
        seen["on_disk"] = upload.file._rolled
        return await real(upload)
    monkeypatch.setattr(main, "_ingest_upload", spy)
    r = client.post("/api/analyze", files={"file": ("big.txt", b"a" * (3 * 1024 * 1024))})
    assert r.status_code == 400 and "too long" in r.json()["detail"]
    assert seen == {"on_disk": False}


def test_expired_contracts_leave_memory_without_another_request(monkeypatch):
    from app.store import DocStore
    store = DocStore(ttl_s=0.01)
    store.put({"doc_id": "d", "text": "secret"})
    monkeypatch.setattr(main, "STORE", store)
    monkeypatch.setattr(main, "KEEP_WARM_EVERY_S", 0.01)

    async def no_network():
        pass
    monkeypatch.setattr(main, "_warm_fw", no_network)

    async def go():
        task = asyncio.create_task(main._keep_warm_loop())
        for _ in range(200):
            if not store._docs:
                break
            await asyncio.sleep(0.01)
        task.cancel()
    asyncio.run(go())
    assert not store._docs
