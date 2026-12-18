"""Fit the §5.3 no_escalation rule on CUAD TRAIN/val only (never test).

    .venv/bin/python -m eval.escalation

For each val contract with at least one CUAD check in the mid band
(T_lo <= p < T_hi, using the cached train Pass-1 scores), make ONE GLM-low call
for every CUAD check with p >= T_lo (as the cascade does), verify the quotes in
code, and measure per check the precision of "escalated" items (mid band, GLM
present, quote verified) against CUAD gold. Precision < 0.8 -> no_escalation.
A check with no escalated items on val keeps escalation (no evidence to switch).
"""
from __future__ import annotations

import asyncio
import json
import uuid

from app import config, thresholds as th
from app.checks import cuad_checks
from app.fw import FwClient, FwUsage
from app.glm import verify_checks
from app.verify import check_quote

from .cuad import RESULTS, TRAIN_FILE, load, split_train

RAW = RESULTS / "escalation_val_raw.jsonl"
OUT = RESULTS / "escalation_val.json"
TUNE_RAW = RESULTS / "train_rune_pass1.jsonl"
MIN_PRECISION = 0.8


def mid_band(cid: str, p: float) -> bool:
    t = th.thresholds_for(cid)
    return t.t_lo <= p < t.t_hi


async def collect(val_docs, scores) -> dict:
    done = {}
    if RAW.exists():
        for line in RAW.read_text().splitlines():
            r = json.loads(line)
            if not r.get("exception"):      # failed rows are retried on resume (review #14)
                done[r["title"]] = r
    checks = list(cuad_checks())
    todo = []
    for d in val_docs:
        p = scores.get(d["title"], {})
        if d["title"] in done or not any(c.id in p and mid_band(c.id, p[c.id]) for c in checks):
            continue
        todo.append(d)
    print(f"val: {len(val_docs)} contracts, {len(todo)} need a GLM call ({len(done)} cached)")
    sem = asyncio.Semaphore(6)
    async with FwClient() as fw:
        async def one(d):
            async with sem:
                p = scores[d["title"]]
                gated = [c for c in checks if c.id in p and p[c.id] >= th.thresholds_for(c.id).t_lo]
                u = FwUsage()
                try:
                    res, _ = await verify_checks(fw, gated, {"sections": d["sections"], "text": d["text"]},
                                                 str(uuid.uuid4()), usage=u)
                    out = {}
                    for cid, g in res.items():
                        qc = check_quote(g.quote, g.section, d["sections"]) if (not g.failed and g.present) else None
                        out[cid] = {"failed": g.failed, "present": None if g.failed else g.present,
                                    "verified": bool(qc and qc.found)}
                    r = {"title": d["title"], "glm": out, "cost": u.cost(config.GLM_MODEL), "errors": u.errors}
                except Exception as e:  # noqa: BLE001
                    r = {"title": d["title"], "exception": f"{type(e).__name__}: {str(e)[:200]}",
                         "cost": u.cost(config.GLM_MODEL)}
                with RAW.open("a") as f:
                    f.write(json.dumps(r) + "\n")
                done[d["title"]] = r
                print(".", end="", flush=True)
        await asyncio.gather(*(one(d) for d in todo))
    print()
    return done


def fit(val_docs, scores, glm_rows) -> dict:
    per = {}
    for c in cuad_checks():
        esc, pos = 0, 0
        mid_n = 0
        for d in val_docs:
            p = scores.get(d["title"], {}).get(c.id)
            if p is None or not mid_band(c.id, p):
                continue
            mid_n += 1
            g = (glm_rows.get(d["title"]) or {}).get("glm", {}).get(c.id)
            if g and not g["failed"] and g["present"] and g["verified"]:
                esc += 1
                pos += d["gold"][c.id]["present"]
        prec = pos / esc if esc else None
        per[c.id] = {"mid_band_n": mid_n, "escalated_n": esc, "escalated_gold_positive": pos,
                     "escalated_precision": prec,
                     "no_escalation": prec is not None and prec < MIN_PRECISION}
    return per


def main() -> None:
    docs, _ = load(TRAIN_FILE)
    _, val_docs = split_train(docs)
    scores = {}
    for line in TUNE_RAW.read_text().splitlines():
        r = json.loads(line)
        if "p" in r:
            scores[r["title"]] = r["p"]
    glm_rows = asyncio.run(collect(val_docs, scores))
    per = fit(val_docs, scores, glm_rows)
    spend = sum(r.get("cost", 0) for r in glm_rows.values())
    report = {"split": "CUAD train/val (20%, deterministic title hash)", "val_n": len(val_docs),
              "glm_calls": len(glm_rows), "exceptions": sum(1 for r in glm_rows.values() if r.get("exception")),
              "rule": f"escalated precision < {MIN_PRECISION} -> no_escalation; no escalated items on val -> keep escalation",
              "spend_usd": round(spend, 5), "per_check": per}
    OUT.write_text(json.dumps(report, indent=2) + "\n")

    data = json.loads(th.TH_PATH.read_text())
    for cid, m in per.items():
        data["per_check"][cid].pop("no_escalation", None)
        if m["no_escalation"]:
            data["per_check"][cid]["no_escalation"] = True
    data.pop("no_escalation_rule", None)
    data["no_escalation_source"] = (f"Fitted by eval/escalation.py on CUAD train/val only (n={len(val_docs)}): a check whose "
                                    f"escalated (mid-band, GLM-verified) precision on val is under {MIN_PRECISION} sends those "
                                    "items to ASK_A_LAWYER for review. Test was not used.")
    th.TH_PATH.write_text(json.dumps(data, indent=2) + "\n")
    th.load.cache_clear()
    print(f"{'check':40} mid  esc  pos  prec   no_escalation")
    for cid, m in per.items():
        pr = "  n/a" if m["escalated_precision"] is None else f"{m['escalated_precision']:5.2f}"
        print(f"{cid:40} {m['mid_band_n']:3} {m['escalated_n']:4} {m['escalated_gold_positive']:4} {pr}  {m['no_escalation']}")
    print(f"spend ${spend:.4f}")


if __name__ == "__main__":
    main()
