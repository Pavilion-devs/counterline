"""M8: does one warm shared connection make the board faster? 5 boards before, 5 after.

  before: a fresh FwClient per board (what the app did: a new TLS handshake each time)
  after:  ONE FwClient for all the after-boards, HEADed just before each one (what the
          app's keep-warm loop keeps ready)

Every contract runs on both sides, back to back, and the side that goes first alternates,
so a network change mid-run doesn't skew one side. Same 5 CUAD test contracts for both,
one at a time, fresh session ids (Rune's KV cache cold each time, as in eval/speed.py). Server
time = Fireworks server-processing time summed over the Pass-1 calls; wall time = the
same calls measured from Lagos; to_board_s adds the local work before the board event.

Stops before the next board once spend so far has reached $0.02.

    .venv/bin/python -m eval.warm_check     # 10 boards, ~$0.004 (needs a live key)

LIVE CALLS: this spends real credit (capped at $0.02).
"""
from __future__ import annotations

import asyncio
import json
import statistics
import sys
import time
from pathlib import Path

from eval.speed import board_once

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "eval" / "results" / "warm_check.json"
N = 5
SPEND_CAP_USD = 0.02


def _med(rows, key):
    xs = [r[key] for r in rows if key in r]
    return round(statistics.median(xs), 4) if xs else None


async def main() -> int:
    from app import config
    from app.fw import FwClient
    from eval.cuad import TEST_FILE, load
    if not config.has_live_key():
        print("no live key configured", file=sys.stderr)
        return 2
    docs, _ = load(TEST_FILE)
    docs = docs[:N]

    before, after, heads = [], [], []
    spend = 0.0
    warm = FwClient(keepalive_expiry=180.0)                  # one client for every after-board
    try:
        for i, d in enumerate(docs):
            title = d["title"][:60]
            # both sides run on every contract; which goes first alternates
            for side in (("before", "after") if i % 2 == 0 else ("after", "before")):
                if spend >= SPEND_CAP_USD:
                    print(f"stopping: spend ${spend:.4f} has reached the ${SPEND_CAP_USD} cap", flush=True)
                    break
                if side == "before":                         # a fresh client per board
                    async with FwClient() as fw:
                        row = await board_once(fw, d["text"], d["sections"])
                    before.append({"title": title, **row})
                else:                                        # HEAD the shared client, then the board
                    t0 = time.monotonic()
                    status = "ok"
                    try:
                        await warm.warm()
                    except Exception as e:  # noqa: BLE001 - report it, keep going
                        status = type(e).__name__
                    heads.append({"title": title, "status": status,
                                  "elapsed_s": round(time.monotonic() - t0, 3)})
                    print("head", heads[-1], flush=True)
                    row = await board_once(warm, d["text"], d["sections"])
                    after.append({"title": title, **row})
                spend += row.get("cost_usd", 0.0)
                print(side, {"title": title, **row}, flush=True)
    finally:
        await warm.aclose()

    data = {"date": time.strftime("%Y-%m-%d"), "n": N,
            "before": before, "after": after, "heads": heads,
            "median": {"before": {k: _med(before, k) for k in ("server_s", "wall_s", "to_board_s")},
                       "after": {k: _med(after, k) for k in ("server_s", "wall_s", "to_board_s")}},
            "spend_usd": round(spend, 6), "spend_cap_usd": SPEND_CAP_USD}
    OUT.write_text(json.dumps(data, indent=1) + "\n")
    print(json.dumps({"median": data["median"], "spend_usd": data["spend_usd"]}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
