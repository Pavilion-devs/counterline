"""API tests: replay mode works with no key; live endpoints refuse without one;
SSE headers; upload guards surface as clean 400s."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def no_key_client(monkeypatch):
    monkeypatch.setenv("REPLAY_ONLY", "1")
    from app.main import app
    return TestClient(app)


def _events(text: str) -> list[tuple[str, dict]]:
    out, ev = [], None
    for line in text.splitlines():
        if line.startswith("event: "):
            ev = line[7:]
        elif line.startswith("data: ") and ev:
            out.append((ev, json.loads(line[6:])))
            ev = None
    return out


def test_health_reports_replay_mode(no_key_client):
    r = no_key_client.get("/health")
    assert r.json() == {"ok": True, "live": False, "replay_only": True,
                        "product": "Counterline", "description": "contract stress-tester"}


def test_samples_listed(no_key_client):
    r = no_key_client.get("/api/samples")
    assert r.status_code == 200
    ids = {s["id"] for s in r.json()}
    assert {"operaltd", "msdirect", "tickets"} <= ids


@pytest.mark.parametrize("sid", ["operaltd", "msdirect", "tickets"])
def test_replay_streams_real_events_without_key(no_key_client, sid):
    r = no_key_client.get(f"/api/replay/{sid}")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["cache-control"] == "no-cache"
    assert r.headers["x-accel-buffering"] == "no"
    evs = _events(r.text)
    names = [e for e, _ in evs]
    assert names[0] == "meta" and "board" in names and "confirm" in names and names[-1] == "done"
    # board comes before confirm (GLM never blocks the board)
    assert names.index("board") < names.index("confirm")
    board = dict(evs)["board"]
    assert board["timings"]["pass1_server_s"] > 0   # real recorded timing, not zero
    assert len(board["checks"]) == 18


def test_replay_unknown_sample_is_a_clean_live_only_event(no_key_client):
    # M5d: in replay mode nothing answers with a raw 404 — one `live_only` SSE event instead
    assert no_key_client.get("/api/replay/../../.env").status_code == 404   # normalised to /.env: static, not served
    r = no_key_client.get("/api/replay/nope")
    assert r.status_code == 200
    assert _events(r.text) == [("live_only", {"available": False, "live_only": True,
                                              "message": "This isn't one of the recorded samples."})]


def test_live_analyze_without_key_says_live_only(no_key_client):
    r = no_key_client.post("/api/analyze", data={"text": "x" * 500})
    assert r.status_code == 200
    body = r.json()
    assert body["available"] is False and body["live_only"] is True and "doc_id" not in body
    assert "FIREWORKS_API_KEY" in body["message"] and set(body["samples"]) == {"operaltd", "msdirect", "tickets"}


def test_10_oversized_upload_rejected_with_bounded_read(monkeypatch):
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-not-a-real-key")
    monkeypatch.delenv("REPLAY_ONLY", raising=False)
    from starlette.datastructures import UploadFile as StarletteUpload
    from app import main
    seen = {}
    orig = StarletteUpload.read

    async def spy(self, size=-1):
        seen["size"] = size
        return await orig(self, size)

    monkeypatch.setattr(StarletteUpload, "read", spy)
    c = TestClient(main.app)
    big = b"a" * (main.MAX_UPLOAD_BYTES + 5000)
    r = c.post("/api/analyze", files={"file": ("big.txt", big, "text/plain")})
    assert r.status_code == 413
    assert seen["size"] == main.MAX_UPLOAD_BYTES + 1     # never asked for more than cap + 1


def test_10_replay_only_serves_allowlisted_ids(no_key_client, monkeypatch, tmp_path):
    from app import main
    # a real .jsonl that is NOT in samples/contracts.json must not be served
    (tmp_path / "rogue.jsonl").write_text('{"event": "meta", "data": {}}\n')
    monkeypatch.setattr(main, "REPLAYS_DIR", tmp_path)
    for bad in ("rogue", "..%2F..%2Fsamples%2Freplays%2Ftickets"):
        r = no_key_client.get(f"/api/replay/{bad}")
        assert "event: meta" not in r.text            # never served (a live_only event, or not routed at all)
    assert _events(no_key_client.get("/api/replay/rogue").text)[0][0] == "live_only"
    assert main._replay_path("../tickets") is None
    assert main._replay_path("rogue") is None


def test_benchmark_endpoint_serves_generated_json(no_key_client, monkeypatch, tmp_path):
    from app import main
    monkeypatch.setattr(main, "BENCHMARK_SUMMARY", tmp_path / "missing.json")
    assert no_key_client.get("/api/benchmark").status_code == 404
    p = tmp_path / "s.json"
    p.write_text('{"contracts_benchmarked": 92}')
    monkeypatch.setattr(main, "BENCHMARK_SUMMARY", p)
    monkeypatch.setattr(main, "SPEED_FINAL", tmp_path / "no_speed.json")
    monkeypatch.setattr(main, "FIXLOOP_LIVE", tmp_path / "no_fixloop.json")
    # the optional speed_final / fixloop keys are attached on top, None when absent (review M5d #1)
    body = no_key_client.get("/api/benchmark").json()
    assert body["contracts_benchmarked"] == 92 and body["speed_final"] is None and body["fixloop"] is None


def test_whatif_endpoint_recomputes_from_verified_fields_only(no_key_client):
    fields = {"fee": {"status": "verified", "value": 6000, "period": "month"},
              "initial_term_months": {"status": "verified", "value": 12},
              "payment_days": {"status": "dropped", "value": 90, "reason": "number_not_in_quote"}}
    r = no_key_client.post("/api/whatif", json={"fields": fields, "confirmed_checks": ["CUAD_UNCAPPED_LIABILITY"]})
    assert r.status_code == 200
    c = r.json()["computed"]
    assert c["total_value"] == 72000
    assert {l["id"]: l for l in c["lines"]}["payment"]["available"] is False   # dropped value not used
    claim = {w["id"]: w for w in c["whatifs"]}["claim_250k"]
    assert claim["exposure"] == 250000 and claim["basis"] == "uncapped"
    slid = no_key_client.post("/api/whatif", json={"fields": fields, "overrides": {"total_value": 30000, "duration_months": 6}}).json()
    assert slid["computed"]["total_value"] == 30000 and slid["computed"]["monthly_fee"] == 5000
    assert no_key_client.post("/api/whatif", json={"fields": {}, "overrides": {"total_value": -5}}).status_code == 400


def test_upload_guard_clean_400(monkeypatch):
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-not-a-real-key")
    monkeypatch.delenv("REPLAY_ONLY", raising=False)
    from app.main import app
    c = TestClient(app)
    r = c.post("/api/analyze", files={"file": ("scan.pdf", b"%PDF-1.4 junk", "application/pdf")})
    assert r.status_code == 400
    r2 = c.post("/api/analyze", data={"text": "too short"})
    assert r2.status_code == 400  # pasted text goes through the same guards as files
    r3 = c.get("/api/stream/not-a-real-doc")
    assert r3.status_code == 404
