"""M5b live acceptance, through the real HTTP API (FastAPI TestClient + live Fireworks).

  1. analyze samples/tickets.txt (v1), then samples/tickets_v2.txt as its v2
     (new doc_id, same session_id) and record the diff
  2. stream DeepSeek counter-wording for every flagged v1 row; log time to first token
  3. build "Proposed Redlines.docx" and check it opens

Writes eval/results/m5b_live.json: timings, counts and statuses only (no generated text).
The .docx goes to eval/results/local/ (gitignored).

  .venv/bin/python -m eval.m5b_live
"""
from __future__ import annotations

import io
import json
import statistics
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "eval" / "results" / "m5b_live.json"
LOCAL = ROOT / "eval" / "results" / "local"


def events(text: str) -> list[tuple[str, dict]]:
    out, ev = [], None
    for line in text.splitlines():
        if line.startswith("event: "):
            ev = line[7:]
        elif line.startswith("data: ") and ev:
            out.append((ev, json.loads(line[6:])))
            ev = None
    return out


def main() -> int:
    from app import config, main as app_main
    if not config.has_live_key():
        print("no live key configured", file=sys.stderr)
        return 2
    c = TestClient(app_main.app)
    res: dict = {"date": time.strftime("%Y-%m-%d"), "contract": "samples/tickets.txt -> samples/tickets_v2.txt"}

    # ---- v1
    r1 = c.post("/api/analyze", data={"text": (ROOT / "samples/tickets.txt").read_text()}).json()
    t0 = time.time()
    ev1 = events(c.get(f"/api/stream/{r1['doc_id']}").text)
    res["v1_wall_s"] = round(time.time() - t0, 3)
    d1 = dict(ev1)
    rows1 = d1["confirm"]["rows"]
    res["v1"] = {"buckets": {k: v["bucket"] for k, v in rows1.items() if v["bucket"] != "NOT_FLAGGED"},
                 "cost_usd": d1["done"]["cost_usd"], "timings": d1["done"]["timings"]}

    # ---- v2 (same session)
    r2 = c.post("/api/analyze", data={"text": (ROOT / "samples/tickets_v2.txt").read_text(),
                                      "prev_doc_id": r1["doc_id"]}).json()
    assert r2["session_id"] == r1["session_id"] and r2["doc_id"] != r1["doc_id"]
    t0 = time.time()
    ev2 = events(c.get(f"/api/stream/{r2['doc_id']}").text)
    res["v2_wall_s"] = round(time.time() - t0, 3)
    names = [e for e, _ in ev2]
    d2 = dict(ev2)
    td, df = d2["text_diff"], d2["diff"]
    res["v2"] = {
        "event_order": names,
        "same_session_id": True,
        "text_diff_stats": td["stats"],
        "changed_sections": [(ch["v1_section"], ch["v2_section"]) for ch in td["changes"]],
        "diff_summary": df["summary"],
        "deadband": df["deadband"]["value"],
        "system2_rerun": df["system2_rerun"], "system2_reused": df["system2_reused"],
        "checks_that_moved": [{k: x[k] for k in ("id", "status", "bucket_v1", "bucket_v2", "p_v1", "p_v2", "dp",
                                                 "borderline")}
                              for x in df["checks"] if x["bucket_flip"] or x["status"] != "unchanged"
                              or abs(x["dp"] or 0) >= 0.05],
        "numbers_changed": d2.get("numbers", {}).get("changed_vs_v1"),
        "cost_usd": d2["done"]["cost_usd"], "timings": d2["done"]["timings"], "errors": d2["done"]["errors"],
        "board_pass1_wall_s": d2["board"]["timings"]["pass1_wall_s"],
    }

    # ---- DeepSeek, streamed, for each flagged v1 row
    from app import negotiate
    streams = []
    for cid, row in rows1.items():
        if not negotiate.eligible(row):
            continue
        t0 = time.time()
        r = c.get(f"/api/negotiate/{r1['doc_id']}/{cid}")
        evs = events(r.text)
        done = dict(evs).get("done")
        if done is None:
            streams.append({"check": cid, "error": dict(evs).get("error")})
            continue
        p = done["parts"]
        streams.append({"check": cid, "bucket": row["bucket"], "mode": dict(evs)["meta"]["mode"],
                        "deltas": sum(1 for e, _ in evs if e == "delta"), **done["timing"],
                        "client_wall_s": round(time.time() - t0, 3), "cost_usd": done["cost_usd"],
                        "parts_present": {k: bool(v) for k, v in p.items()},
                        "counter_wording_chars": len(p["counter_wording"])})
    ok = [s for s in streams if "ttft_content_s" in s]
    res["deepseek"] = {
        "model": config.DEEPSEEK_MODEL, "reasoning_effort": "none", "calls": streams,
        "ttft_content_s_median": statistics.median(s["ttft_content_s"] for s in ok) if ok else None,
        "ttft_content_s_max": max((s["ttft_content_s"] for s in ok), default=None),
        "tokens_per_s_median": statistics.median(s["tokens_per_s_after_first"] for s in ok
                                                 if s.get("tokens_per_s_after_first")) if ok else None,
        "note": "TTFT = request sent -> first visible token, measured from Lagos (wall time, includes network)",
    }

    # ---- Redline addendum
    r = c.get(f"/api/redlines/{r1['doc_id']}")
    res["redlines"] = {"status": r.status_code, "content_disposition": r.headers.get("content-disposition")}
    if r.status_code == 200:
        import docx
        LOCAL.mkdir(parents=True, exist_ok=True)
        (LOCAL / "Proposed Redlines (tickets).docx").write_bytes(r.content)
        d = docx.Document(io.BytesIO(r.content))
        import zipfile
        xml = zipfile.ZipFile(io.BytesIO(r.content)).read("word/document.xml").decode()
        res["redlines"].update(bytes=len(r.content), opens_with_python_docx=True, paragraphs=len(d.paragraphs),
                               tracked_deletions=xml.count("<w:del "), tracked_insertions=xml.count("<w:ins "))

    res["total_cost_usd"] = round(res["v1"]["cost_usd"] + res["v2"]["cost_usd"]
                                  + sum(s.get("cost_usd", 0) for s in streams), 6)
    OUT.write_text(json.dumps(res, indent=2))
    print(json.dumps({k: res[k] for k in ("v1_wall_s", "v2_wall_s", "total_cost_usd")}, indent=2))
    print(json.dumps(res["v2"], indent=2)[:3000])
    print(json.dumps({k: v for k, v in res["deepseek"].items() if k != "calls"}, indent=2))
    for s in streams:
        print(s)
    print(res["redlines"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
