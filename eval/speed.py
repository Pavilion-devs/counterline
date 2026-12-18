"""Re-measure the 18-check board on the final code (M5d), so the headline numbers have a
current source: eval/results/speed_final.json.

Runs the production pipeline (`analyze_stream`) on every CUAD test contract the
benchmark used (<= 120K chars) and stops right after the `board` event, so only
Rune Pass 1 is called (Pass 2 and GLM never start; no System-2 plan runs on a v1).
One cold run per contract, each with a fresh session id, one at a time over one
reused HTTPS connection (TLS warm after the first row; Rune's KV cache cold each
time, since the session id changes). The input is sectionised before the clock
starts. Server time = Fireworks `fireworks-server-processing-time` summed over the
Pass-1 calls; wall time = measured from Lagos for the same calls.

    .venv/bin/python -m eval.speed              # ~$0.04
    .venv/bin/python -m eval.speed --summarize  # recompute the summary from saved rows, $0
"""
from __future__ import annotations

import asyncio
import json
import statistics
import sys
import time
import uuid
from contextlib import aclosing
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "eval" / "results" / "speed_final.json"


async def board_once(fw, text: str, sections) -> dict:
    from app.pipeline import analyze_stream
    doc = {"doc_id": str(uuid.uuid4()), "session_id": str(uuid.uuid4()), "text": text,
           "sections": sections, "warnings": []}
    t0 = time.monotonic()
    async with aclosing(analyze_stream(fw, doc, with_numbers=False)) as evs:
        async for ev in evs:
            if ev["event"] == "board":
                b = ev["data"]
                return {"server_s": b["timings"]["pass1_server_s"], "wall_s": b["timings"]["pass1_wall_s"],
                        "to_board_s": round(time.monotonic() - t0, 3), "cost_usd": b["cost_usd"],
                        "checks": len(b["checks"]), "missing": len(b["missing"]), "requests": b["requests"]}
            if ev["event"] == "error":
                return {"error": ev["data"]["message"]}
    return {"error": "no board event"}


def _hu(x: float, digits: int) -> float:
    """Round half UP, never toward a faster-looking number (review M5d #5): Python's
    round() is banker's rounding, and the 0.0715 / 0.425 medians rounded DOWN to 0.071 / 0.42."""
    return float(Decimal(str(x)).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))


def _p(xs, q):
    xs = sorted(xs)
    if not xs:
        return None
    k = (len(xs) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


NOTE = ("Production pipeline up to the board event (Rune Pass 1 only; no System-2 plan runs on a v1). "
        "Cold per contract: a fresh session id, so Rune's KV cache is cold each time. The contracts run "
        "one at a time over ONE reused HTTPS connection, so TLS is warm after the first row. The input "
        "was sectionised before the clock started. Server time = Fireworks server-processing time summed "
        "over the Pass-1 calls; wall time = the same calls measured from Lagos; to_board_s adds the local "
        "work before the board event. Same contracts as the BENCHMARK.md speed table. Medians are rounded "
        "half-up, never toward faster.")


def summarize(rows: list[dict], skipped_over_120k: int = 0, date: str | None = None) -> dict:
    """Pure summary over saved rows, so it can be recomputed without new calls.
    `date` is the run date; pass the saved summary's date when recomputing so a
    `--summarize` doesn't re-date the original run. An empty (or all-error) row
    list yields null medians and 0.0 spend instead of raising."""
    from app import config
    ok = [r for r in rows if "error" not in r]
    srv, wall, tob = [r["server_s"] for r in ok], [r["wall_s"] for r in ok], [r["to_board_s"] for r in ok]

    def _med(xs, digits):
        return _hu(statistics.median(xs), digits) if xs else None

    def _p90(xs, digits):
        v = _p(xs, 0.9)
        return _hu(v, digits) if v is not None else None

    return {
        "date": date or time.strftime("%Y-%m-%d"), "model": config.RUNE_MODEL,
        "contracts": len(rows), "ok": len(ok), "errors": len(rows) - len(ok),
        "skipped_over_120k": skipped_over_120k,
        "checks": ok[0]["checks"] if ok else None,
        "server_s_median": _med(srv, 4), "server_s_p90": _p90(srv, 4),
        "wall_s_median": _med(wall, 3), "wall_s_p90": _p90(wall, 3),
        "to_board_s_median": _med(tob, 3), "to_board_s_p90": _p90(tob, 3),
        "cost_usd_mean": round(statistics.mean(r["cost_usd"] for r in ok), 6) if ok else None,
        "spend_usd": round(sum(r["cost_usd"] for r in ok), 6),
        "chars_median": int(statistics.median(r["chars"] for r in ok)) if ok else None,
        "note": NOTE,
    }


async def main() -> int:
    from app import config
    from app.fw import FwClient
    from eval.cuad import TEST_FILE, load
    if "--summarize" in sys.argv:
        data = json.loads(OUT.read_text())
        old = data.get("summary") or {}
        data["summary"] = summarize(data["rows"], old.get("skipped_over_120k", 0), date=old.get("date"))
        OUT.write_text(json.dumps(data, indent=1) + "\n")
        print(json.dumps(data["summary"], indent=1))
        return 0
    if not config.has_live_key():
        print("no live key configured", file=sys.stderr)
        return 2
    docs, skipped = load(TEST_FILE)
    rows = []
    async with FwClient() as fw:
        for i, d in enumerate(docs):
            r = await board_once(fw, d["text"], d["sections"])
            rows.append({"title": d["title"][:60], "chars": len(d["text"]), **r})
            print(f"{i + 1}/{len(docs)} {r.get('wall_s', r.get('error'))}", flush=True)
    summary = summarize(rows, len(skipped))
    OUT.write_text(json.dumps({"summary": summary, "rows": rows}, indent=1) + "\n")
    print(json.dumps(summary, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
