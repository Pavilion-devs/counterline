"""End-to-end engine run over the HTTP API (M5d).

Replay (default, no key needed — forces REPLAY_ONLY=1):
    .venv/bin/python -m eval.e2e
  For each of the 3 samples: analyze (live-only answer) -> board -> confirm -> numbers
  -> what-if -> v2 diff -> negotiate -> preview -> .docx, plus probes for things that
  aren't recorded. Fails on any 5xx, and on any raw 404/409 (replay mode must answer
  with the live_only envelope instead). Writes eval/results/e2e_replay.json.

Live (needs FIREWORKS_API_KEY; a few cents at most):
    .venv/bin/python -m eval.e2e --live
  The same flow on eval/fixtures/freelance_msa.txt (a freelancer-style MSA written for
  testing, fictional parties), including a real v2 edit. Writes eval/results/e2e_live.json.
"""
from __future__ import annotations

import io
import json
import os
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "eval" / "results"
FREELANCE = ROOT / "eval" / "fixtures" / "freelance_msa.txt"
V2_OLD = ("Provider shall indemnify and hold harmless Client against all claims arising from the services, "
          "and Provider's liability under this Section 5 shall be unlimited.")
V2_NEW = ("Each party's total liability under this Agreement, including under this Section 5, shall not exceed "
          "the fees paid in the twelve (12) months preceding the claim.")


def events(text: str) -> list[tuple[str, dict]]:
    out, ev = [], None
    for line in text.splitlines():
        if line.startswith("event: "):
            ev = line[7:]
        elif line.startswith("data: ") and ev:
            out.append((ev, json.loads(line[6:])))
            ev = None
    return out


class Run:
    """Records every call; `bad` collects 5xx (always) and raw 404/409 (replay mode)."""

    def __init__(self, client, replay: bool):
        self.c, self.replay, self.calls, self.bad = client, replay, [], []

    def _log(self, method, path, r, t0, note=""):
        self.calls.append({"method": method, "path": path, "status": r.status_code,
                           "ms": round((time.monotonic() - t0) * 1000, 1), "note": note})
        if r.status_code >= 500 or (self.replay and r.status_code in (404, 409)):
            self.bad.append(f"{method} {path} -> {r.status_code}: {r.text[:200]}")
        return r

    def get(self, path, note=""):
        t0 = time.monotonic()
        return self._log("GET", path, self.c.get(path), t0, note)

    def post(self, path, note="", **kw):
        t0 = time.monotonic()
        return self._log("POST", path, self.c.post(path, **kw), t0, note)


def _whatif_body(confirm_rows: dict, nums: dict) -> dict:
    return {"fields": nums.get("fields") or {},
            "confirmed_checks": [cid for cid, r in confirm_rows.items() if r["bucket"] == "CONFIRMED"],
            "ask_lawyer_checks": [cid for cid, r in confirm_rows.items() if r["bucket"] == "ASK_A_LAWYER"]}


def _docx_ok(r) -> bool:
    try:
        zf = zipfile.ZipFile(io.BytesIO(r.content))
        return "word/document.xml" in zf.namelist()
    except zipfile.BadZipFile:
        return False


def run_replay() -> dict:
    os.environ["REPLAY_ONLY"] = "1"
    from fastapi.testclient import TestClient
    from app import main, negotiate
    run = Run(TestClient(main.app), replay=True)
    out: dict = {"mode": "replay", "samples": {}, "probes": {}}

    h = run.get("/health").json()
    assert h["replay_only"] is True
    samples = {s["id"]: s for s in run.get("/api/samples").json()}
    out["probes"]["analyze_own_contract"] = run.post("/api/analyze", data={"text": "x" * 500}).json().get("live_only")
    out["probes"]["benchmark"] = run.get("/api/benchmark").status_code

    for sid, s in samples.items():
        rep = s.get("replay") or {}
        res: dict = {}
        evs = events(run.get(f"/api/replay/{sid}").text)
        names = [e for e, _ in evs]
        d = dict(evs)
        res["events"] = names
        res["badge"] = (d.get("meta") or {}).get("replay", {}).get("badge")
        assert names[0] == "meta" and names[-1] == "done" and names.index("board") < names.index("confirm"), names
        assert "numbers" in names, f"{sid}: replay has no numbers event (re-record)"
        # the same recording via the live stream endpoint (a sample id is never a live doc)
        assert [e for e, _ in events(run.get(f"/api/stream/{sid}").text)] == names
        rows = d["confirm"]["rows"]
        res["buckets"] = d["confirm"]["bucket_counts"]
        res["numbers_status"] = d["numbers"]["status"]

        # what-if: recompute from the recorded verified fields, then move a slider
        body = _whatif_body(rows, d["numbers"])
        w = run.post("/api/whatif", json=body)
        assert w.status_code == 200, w.text
        w2 = run.post("/api/whatif", json={**body, "overrides": {"total_value": 50000, "duration_months": 6}})
        assert w2.status_code == 200 and w2.json()["computed"]["total_value"] == 50000
        res["whatifs_available"] = sum(1 for x in w.json()["computed"]["whatifs"] if x["available"])

        # v1 -> v2 diff
        if rep.get("v2"):
            v2 = dict(events(run.get(f"/api/replay/{rep['v2']}").text))
            assert "text_diff" in v2 and "diff" in v2, list(v2)
            res["v2"] = {"id": rep["v2"], "summary": v2["diff"]["summary"],
                         "changed_vs_v1": sorted((v2["numbers"].get("changed_vs_v1") or {}))}

        # negotiate + preview: the recorded ones, and one that isn't recorded
        eligible = [cid for cid, r in rows.items() if negotiate.eligible(r)]
        res["advice"], res["previews"] = {}, {}
        for cid in rep.get("advice") or []:
            nev = events(run.get(f"/api/negotiate/{sid}/{cid}").text)
            nd = dict(nev)
            assert [e for e, _ in nev][0] == "meta" and "done" in nd and nd["meta"]["badge"] == "RECORDED REPLAY"
            res["advice"][cid] = {"deltas": sum(1 for e, _ in nev if e == "delta"),
                                  "has_counter_wording": bool(nd["done"]["parts"]["counter_wording"])}
        for cid in rep.get("previews") or []:
            pv = run.post(f"/api/preview/{sid}/{cid}").json()
            assert pv["badge"] == "RECORDED REPLAY" and pv["recorded_replay"] is True
            res["previews"][cid] = {"verdict": pv["verdict"], "label": pv["label"],
                                    "p_before": pv["p_before"], "p_after": pv["p_after"]}
        other = next((cid for cid in eligible if cid not in (rep.get("advice") or [])), None)
        if other:
            ne = events(run.get(f"/api/negotiate/{sid}/{other}").text)
            assert ne[0][0] == "live_only", ne
            pv = run.post(f"/api/preview/{sid}/{other}").json()
            assert pv["live_only"] is True
            res["not_recorded_probe"] = other
        # custom wording is never previewed from a replay
        assert run.post(f"/api/preview/{sid}/CUAD_UNCAPPED_LIABILITY", json={"wording": "My own wording."}).json()[
            "live_only"] is True

        # .docx
        r = run.get(f"/api/redlines/{sid}")
        if rep.get("redlines"):
            assert _docx_ok(r), r.text[:200]
            xml = zipfile.ZipFile(io.BytesIO(r.content)).read("word/document.xml").decode()
            assert "RECORDED REPLAY" in xml
            res["docx_bytes"] = len(r.content)
        else:
            assert r.json()["live_only"] is True
        out["samples"][sid] = res

    # probes: nothing answers with a raw 404/409 in replay mode
    for path in ("/api/replay/nope", "/api/stream/nope", "/api/negotiate/nope/CUAD_UNCAPPED_LIABILITY",
                 "/api/negotiate/tickets/NOPE"):
        out["probes"][path] = events(run.get(path).text)[0][0]
    for path in ("/api/preview/nope/CUAD_UNCAPPED_LIABILITY", "/api/preview/tickets/NOPE"):
        out["probes"][path] = run.post(path).json().get("live_only")
    out["probes"]["/api/redlines/nope"] = run.get("/api/redlines/nope").json().get("live_only")

    out["calls"] = len(run.calls)
    out["status_counts"] = {str(k): sum(1 for c in run.calls if c["status"] == k)
                            for k in sorted({c["status"] for c in run.calls})}
    out["bad"] = run.bad
    out["ok"] = not run.bad
    return out


def run_live() -> dict:
    os.environ.pop("REPLAY_ONLY", None)
    from fastapi.testclient import TestClient
    from app import config, main, negotiate
    if not config.has_live_key():
        raise SystemExit("no live key configured")
    run = Run(TestClient(main.app), replay=False)
    out: dict = {"mode": "live", "contract": "eval/fixtures/freelance_msa.txt", "steps": {}}
    spend = 0.0
    text = FREELANCE.read_text()
    t0 = time.monotonic()
    a = run.post("/api/analyze", data={"text": text}).json()
    did = a["doc_id"]
    evs = events(run.get(f"/api/stream/{did}").text)
    d = dict(evs)
    assert [e for e, _ in evs][-1] == "done", [e for e, _ in evs]
    spend += d["done"]["cost_usd"]
    rows = d["confirm"]["rows"]
    out["steps"]["analyze"] = {
        "events": [e for e, _ in evs], "board_server_s": d["board"]["timings"]["pass1_server_s"],
        "board_wall_s": d["board"]["timings"]["pass1_wall_s"], "total_wall_s": d["done"]["timings"]["total_wall_s"],
        "buckets": d["confirm"]["bucket_counts"],
        "flagged": sorted(cid for cid, r in rows.items() if r["bucket"] != "NOT_FLAGGED"),
        "numbers_verified": sorted(k for k, v in d["numbers"]["fields"].items() if v["status"] == "verified"),
        "money_lines": [x["text"] for x in d["numbers"]["computed"]["lines"] if x["available"]],
    }
    w = run.post("/api/whatif", json=_whatif_body(rows, d["numbers"]))
    out["steps"]["whatif"] = [x["text"] for x in w.json()["computed"]["whatifs"] if x["available"]]

    assert V2_OLD in text
    v2 = run.post("/api/analyze", data={"text": text.replace(V2_OLD, V2_NEW), "prev_doc_id": did}).json()
    vev = dict(events(run.get(f"/api/stream/{v2['doc_id']}").text))
    spend += vev["done"]["cost_usd"]
    out["steps"]["v2_diff"] = {
        "text_diff": vev["text_diff"]["stats"], "summary": vev["diff"]["summary"],
        "flips": [{k: x[k] for k in ("id", "bucket_v1", "bucket_v2", "dp", "badge", "edit_touched_clause")}
                  for x in vev["diff"]["checks"] if x["bucket_flip"]],
        "system2_rerun": vev["diff"]["system2_rerun"], "system2_reused": vev["diff"]["system2_reused"],
        "changed_vs_v1": vev["numbers"].get("changed_vs_v1"),
    }

    cid = next((c for c in ("CUAD_UNCAPPED_LIABILITY", "FRN_IP_BEFORE_PAYMENT", "FRN_PAYMENT_TERMS")
                if negotiate.eligible(rows.get(c))), None) or next(c for c, r in rows.items() if negotiate.eligible(r))
    nev = events(run.get(f"/api/negotiate/{did}/{cid}").text)
    nd = dict(nev)
    spend += nd["done"]["cost_usd"]
    out["steps"]["negotiate"] = {"check": cid, "mode": nd["meta"]["mode"], "deltas": sum(1 for e, _ in nev if e == "delta"),
                                 "ttft_content_s": nd["done"]["timing"].get("ttft_content_s"),
                                 "truncated": nd["done"]["truncated"],
                                 "parts_present": [k for k, v in nd["done"]["parts"].items() if v]}
    pv = run.post(f"/api/preview/{did}/{cid}").json()
    spend += pv["cost_usd"]
    out["steps"]["preview"] = {k: pv[k] for k in ("verdict", "label", "p_before", "p_after", "band_before",
                                                   "band_after", "side_effect_text", "server_time_s", "wall_time_s")}
    r = run.get(f"/api/redlines/{did}")
    assert _docx_ok(r)
    out["steps"]["docx_bytes"] = len(r.content)
    out["wall_s_total"] = round(time.monotonic() - t0, 2)
    out["spend_usd"] = round(spend, 6)
    out["calls"] = len(run.calls)
    out["bad"] = run.bad
    out["ok"] = not run.bad
    return out


def main() -> int:
    live = "--live" in sys.argv
    res = run_live() if live else run_replay()
    res["date"] = time.strftime("%Y-%m-%d")
    out = RESULTS / ("e2e_live.json" if live else "e2e_replay.json")
    out.write_text(json.dumps(res, indent=1) + "\n")
    print(json.dumps({k: v for k, v in res.items() if k not in ("samples", "steps")}, indent=1))
    print(f"wrote {out.relative_to(ROOT)}: {'OK' if res['ok'] else 'FAILED'}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
