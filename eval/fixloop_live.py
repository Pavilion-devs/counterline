"""M5c live evidence for the verified fix loop, through the real HTTP API.

n >= 10 (check, contract) pairs across risk AND protective checks, including
cases where the wording does NOT help (deliberate no-op wordings, marked
`wording_source: "weak_wording"` in the output).

Per sample: analyze once, stream the board, then for every ELIGIBLE row (the
checks that would get counter-wording in the product) get DeepSeek's wording
and POST /api/preview. Two weak wordings are added on eligible checks.

Writes eval/results/fixloop_live.json: verdict counts, p before -> after,
server and wall times, side-effect counts, spend. No generated text is stored.

    .venv/bin/python -m eval.fixloop_live              # live run (API spend)
    .venv/bin/python -m eval.fixloop_live --relabel    # re-label stored pairs, $0
"""
from __future__ import annotations

import json
import statistics
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "eval" / "results" / "fixloop_live.json"

SAMPLES = ["tickets", "operaltd", "msdirect"]
MAX_PER_SAMPLE = 5
# prefer the checks the demo talks about; everything else eligible follows
PREFER = ["CUAD_UNCAPPED_LIABILITY", "CUAD_CAP_ON_LIABILITY", "CUAD_NON_COMPETE", "CUAD_LIQUIDATED_DAMAGES",
          "CUAD_EXCLUSIVITY", "FRN_KILL_FEE", "CUAD_NOTICE_PERIOD_TO_TERMINATE_RENEWAL", "FRN_INDEMNIFICATION",
          "FRN_PAYMENT_TERMS", "FRN_IP_BEFORE_PAYMENT", "FRN_UNILATERAL_SCOPE", "FRN_UNLIMITED_REVISIONS"]
WEAK_WORDING = "The parties have discussed this clause and agree it is acceptable."
WEAK_ON = ["tickets", "msdirect"]          # sample -> one weak-wording preview on its first eligible check


def events(text: str) -> list[tuple[str, dict]]:
    out, ev = [], None
    for line in text.splitlines():
        if line.startswith("event: "):
            ev = line[7:]
        elif line.startswith("data: ") and ev:
            out.append((ev, json.loads(line[6:])))
            ev = None
    return out


def pick_targets(rows: dict) -> list[str]:
    order = {cid: i for i, cid in enumerate(PREFER)}
    eligible = [cid for cid, row in rows.items() if _negotiate().eligible(row)]
    return sorted(eligible, key=lambda cid: order.get(cid, 99))[:MAX_PER_SAMPLE]


def _negotiate():
    from app import negotiate
    return negotiate


VERDICTS = ("improved", "borderline", "no_change", "worse")


def summarize(pairs: list[dict], spend: float) -> dict:
    """Summary of the evidence. Pure code over the stored pairs (also used by --relabel)."""
    from app import checks as checks_mod
    directional = [c for c in checks_mod.all_checks() if c.polarity != "info"]
    ok = [p for p in pairs if "verdict" in p]
    se_pol = {"risk": 0, "protective": 0}
    pol = {c.id: c.polarity for c in checks_mod.all_checks()}
    for p in ok:
        for cid in p["side_effect_checks"]:
            se_pol[pol[cid]] += 1
    non_target = sum(len(directional) - 1 for _ in ok)      # every other risk / protective check, per pair
    total_se = sum(p["side_effects_n"] for p in ok)
    return {
        "n_pairs": len(pairs), "n_previewed": len(ok),
        "verdict_counts": {v: sum(1 for p in ok if p["verdict"] == v) for v in VERDICTS},
        "verdict_counts_by_source": {
            src: {v: sum(1 for p in ok if p["verdict"] == v and p["wording_source"] == src) for v in VERDICTS}
            for src in ("deepseek_counter_wording", "weak_wording")},
        "deepseek_n": sum(1 for p in ok if p["wording_source"] == "deepseek_counter_wording"),
        "risk_n": sum(1 for p in ok if p["polarity"] == "risk"),
        "protective_n": sum(1 for p in ok if p["polarity"] == "protective"),
        "weak_wording_n": sum(1 for p in ok if p["wording_source"] == "weak_wording"),
        "weak_wording": WEAK_WORDING,
        "side_effect_pairs": sum(1 for p in ok if p["side_effects_n"]),
        "total_side_effects": total_se,
        "side_effects_by_polarity": se_pol,
        "non_target_checks": non_target,
        "side_effect_rate": round(total_se / non_target, 4) if non_target else None,
        "server_time_s_median": statistics.median(p["server_time_s"] for p in ok) if ok else None,
        "wall_time_s_median": statistics.median(p["wall_time_s"] for p in ok) if ok else None,
        "wall_time_s_max": max((p["wall_time_s"] for p in ok), default=None),
        "note": "p_before/p_after are two fresh concurrent Rune Pass-1 runs (separate session ids), "
                "not the stored board score; server time is the SUM of both calls' server time; "
                "wall time measured from Lagos; side effects can include Rune's run-to-run jitter on other checks",
        "spend_usd": round(spend, 6),
    }


def relabel(res: dict) -> dict:
    """Re-label stored pairs with the current label rules (review M5c #2/#3) from their
    stored p values: pure code, no API call. The verdict must not change."""
    from app import checks as checks_mod, fixloop, thresholds as th
    by_id = checks_mod.by_id()
    for p in res["pairs"]:
        if "verdict" not in p:
            continue
        v = fixloop.judge(p["polarity"], p["p_before"], p["p_after"], th.thresholds_for(p["check"]), p["deadband"])
        if v["verdict"] != p["verdict"] or v["band_before"] != p["band_before"] or v["band_after"] != p["band_after"]:
            raise SystemExit(f"verdict changed on relabel: {p['sample']} {p['check']}")
        p["label"], p["direction"] = v["label"], v["direction"]
        se = [{"name": by_id[cid].name, "polarity": by_id[cid].polarity} for cid in p["side_effect_checks"]]
        p["side_effect_text"] = fixloop.side_effect_text(se)
    res["summary"] = summarize(res["pairs"], res["summary"]["spend_usd"])
    res["relabelled"] = time.strftime("%Y-%m-%d") + " (labels from stored p values, no API calls)"
    return res


def main() -> int:
    if "--relabel" in sys.argv:
        res = relabel(json.loads(OUT.read_text()))
        OUT.write_text(json.dumps(res, indent=2) + "\n")
        print(json.dumps(res["summary"], indent=2))
        return 0
    from app import config, main as app_main
    if not config.has_live_key():
        print("no live key configured", file=sys.stderr)
        return 2
    c = TestClient(app_main.app)
    res: dict = {"date": time.strftime("%Y-%m-%d"), "model": config.RUNE_MODEL, "pairs": [], "boards": {}}
    spend = 0.0
    pairs: list[tuple[str, str, str | None]] = []

    for sample in SAMPLES:
        text = (ROOT / "samples" / f"{sample}.txt").read_text()
        d = c.post("/api/analyze", data={"text": text}).json()
        evs = events(c.get(f"/api/stream/{d['doc_id']}").text)
        done = dict(evs).get("done") or {}
        spend += done.get("cost_usd", 0)
        rows = dict(evs)["confirm"]["rows"]
        res["boards"][sample] = {cid: row["bucket"] for cid, row in rows.items() if row["bucket"] != "NOT_FLAGGED"}
        targets = pick_targets(rows)
        for cid in targets:
            pairs.append((sample, d["doc_id"], cid, None))
        if sample in WEAK_ON and targets:
            pairs.append((sample, d["doc_id"], targets[0], WEAK_WORDING))
        print(f"{sample}: {len(targets)} eligible -> {targets}", flush=True)

    for sample, doc_id, cid, custom in pairs:
        wording_source = "deepseek_counter_wording"
        if custom is None:
            evs = events(c.get(f"/api/negotiate/{doc_id}/{cid}").text)
            done = dict(evs).get("done")
            if done is None:
                res["pairs"].append({"sample": sample, "check": cid,
                                     "error": (dict(evs).get("error") or {}).get("message", "negotiate failed")})
                continue
            spend += done.get("cost_usd", 0)
        else:
            wording_source = "weak_wording"
        r = c.post(f"/api/preview/{doc_id}/{cid}", json={} if custom is None else {"wording": custom})
        if r.status_code != 200:
            res["pairs"].append({"sample": sample, "check": cid, "error": f"{r.status_code}: {r.json().get('detail')}"})
            continue
        p = r.json()
        spend += p.get("cost_usd", 0)
        res["pairs"].append({
            "sample": sample, "check": cid, "polarity": p["polarity"], "wording_source": wording_source,
            "mode": p["mode"], "verdict": p["verdict"], "label": p["label"],
            "p_before": p["p_before"], "p_after": p["p_after"], "dp": p["dp"],
            "band_before": p["band_before"], "band_after": p["band_after"], "board_p": p["board_p"],
            "direction": p.get("direction"),
            "side_effects_n": len(p["side_effects"]),
            "side_effect_checks": [x["id"] for x in p["side_effects"]],
            "side_effect_text": p.get("side_effect_text"),
            "server_time_s": p["server_time_s"], "wall_time_s": p["wall_time_s"], "cached": p["cached"],
            "deadband": p["deadband"],
        })
        print(".", end="", flush=True)
    print()

    res["summary"] = summarize(res["pairs"], spend)
    OUT.write_text(json.dumps(res, indent=2) + "\n")
    print(json.dumps(res["summary"], indent=2))
    for p in res["pairs"]:
        print(p.get("verdict", "ERROR"), p["sample"], p["check"], p.get("p_before"), "->", p.get("p_after"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
