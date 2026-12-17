"""M4 benchmark on CUAD test (the 92 contracts <= 120,000 chars), 12 CUAD checks.

    .venv/bin/python -m eval.run              # all arms (resumable) -> eval/results/test_raw.jsonl
    .venv/bin/python -m eval.run --jitter     # 10 test contracts x 3 Rune Pass-1 runs -> jitter.json
    .venv/bin/python -m eval.run --long       # Rune alone on the contracts > 120,000 chars -> long_raw.jsonl
    .venv/bin/python -m eval.run --summarize  # metrics only -> test_summary.json

Arms:
  rune       Rune alone (Pass 1 p, Pass 2 hint) — taken from the cascade's own Rune calls
  glm_low    GLM 5.3 Flash, reasoning_effort "low", all 12 checks, same prompt as the product
  glm_think  GLM 5.3 Flash, default thinking
  cascade    the product: app.pipeline.analyze with the frozen thresholds (all 18 checks run,
             the 12 CUAD checks scored)
Thresholds must be frozen (app/thresholds.json, provisional=false) before this touches test.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics as st
import sys
import time
import uuid

from app import config, rune, thresholds as th
from app.checks import all_checks, cuad_checks
from app.fw import FwClient, FwUsage
from app.glm import verify_checks
from app.pipeline import analyze
from app.verify import check_quote

from .cuad import (RESULTS, TEST_FILE, TRAIN_FILE, apply_platt, aupr, calibration, fit_platt, load,
                   pctl, precision_at_recall, prf, span_match)

RAW = RESULTS / "test_raw.jsonl"
SUMMARY = RESULTS / "test_summary.json"
JITTER = RESULTS / "jitter.json"
LONG = RESULTS / "long_raw.jsonl"
TUNE_RAW = RESULTS / "train_rune_pass1.jsonl"
ARMS = ("cascade", "glm_low", "glm_think")
BUDGET_USD = 4.50          # hard stop for this script's own spend (cap: $5 for all of M4)
CONCURRENCY = 6


def _require_frozen() -> None:
    if th.load().get("provisional", True):
        sys.exit("thresholds.json is still provisional: run eval.tune (train only) before touching test")


# ------------------------------------------------------------------ arms

async def arm_cascade(fw, d) -> dict:
    doc = {"doc_id": str(uuid.uuid4()), "session_id": str(uuid.uuid4()), "text": d["text"],
           "sections": d["sections"], "warnings": []}
    r = await analyze(fw, doc, all_checks())
    keep = ("p", "hint", "bucket", "reason", "escalated", "present", "cited_section",
            "true_section", "quote_status", "quote")
    return {"checks": {cid: {k: row[k] for k in keep} for cid, row in r["checks"].items() if cid.startswith("CUAD_")},
            "timings": r["timings"], "cost": r["cost_usd"], "errors": r["errors"],
            "rune_pass1_server_s": r["pass1"]["timings"]["pass1_server_s"],
            "rune_cost": r["pass1"]["cost_usd"]}


async def arm_glm(fw, d, effort) -> dict:
    u = FwUsage()
    t0 = time.monotonic()
    doc = {"sections": d["sections"], "text": d["text"]}
    res, _ = await verify_checks(fw, list(cuad_checks()), doc, str(uuid.uuid4()), usage=u, reasoning_effort=effort)
    out = {}
    for cid, g in res.items():
        qc = check_quote(g.quote, g.section, d["sections"]) if (not g.failed and g.present) else None
        out[cid] = {"failed": g.failed, "present": None if g.failed else g.present, "cited_section": g.section,
                    "quote": g.quote if not g.failed else None, "quote_status": qc.status if qc else None,
                    "true_section": qc.true_section if qc else None}
    return {"checks": out, "timings": {"server_s": round(u.server_s, 3), "wall_s": round(time.monotonic() - t0, 3)},
            "cost": round(u.cost(config.GLM_MODEL), 6), "errors": u.errors,
            "output_tokens": u.output_tokens}


async def run_all(docs) -> None:
    done: dict[tuple[str, str], dict] = {}
    if RAW.exists():
        for line in RAW.read_text().splitlines():
            r = json.loads(line)
            if not r.get("exception"):
                done[(r["title"], r["arm"])] = r
    spend = sum(r.get("cost", 0) for r in done.values())
    jobs = [(d, a) for d in docs for a in ARMS if (d["title"], a) not in done]
    print(f"test: {len(docs)} contracts x {len(ARMS)} arms; {len(done)} cached, {len(jobs)} to run; spend so far ${spend:.4f}")
    sem = asyncio.Semaphore(CONCURRENCY)
    stop = False

    async with FwClient() as fw:
        async def one(d, arm):
            nonlocal spend, stop
            async with sem:
                if stop:
                    return
                try:
                    if arm == "cascade":
                        r = await arm_cascade(fw, d)
                    else:
                        r = await arm_glm(fw, d, "low" if arm == "glm_low" else None)
                    r.update(title=d["title"], arm=arm)
                except Exception as e:  # noqa: BLE001 - recorded as an arm failure, counted as misses
                    r = {"title": d["title"], "arm": arm, "exception": f"{type(e).__name__}: {str(e)[:300]}", "cost": 0}
                spend += r.get("cost", 0)
                with RAW.open("a") as f:
                    f.write(json.dumps(r) + "\n")
                print("." if not r.get("exception") else "x", end="", flush=True)
                if spend > BUDGET_USD:
                    stop = True
                    print(f"\nBUDGET STOP at ${spend:.4f}")

        await asyncio.gather(*(one(d, a) for d, a in jobs))
    print(f"\ntest spend ${spend:.4f}")


async def run_jitter(docs, n_docs=10, runs=3) -> None:
    """Rune Pass 1 (all 18 checks), fresh session per run, so the cache can't make runs identical."""
    sample = docs[:: max(1, len(docs) // n_docs)][:n_docs]
    checks = list(all_checks())
    out, spend = [], 0.0
    async with FwClient() as fw:
        for d in sample:
            per_run = []
            for _ in range(runs):
                probs, u = await rune.detect(fw, checks, {"sections": d["sections"], "text": d["text"]}, str(uuid.uuid4()))
                per_run.append(probs)
                spend += u.cost(config.RUNE_MODEL)
            out.append({"title": d["title"], "runs": per_run})
            print(".", end="", flush=True)

    def band(cid, p):
        t = th.thresholds_for(cid)
        return "NF" if p < t.t_lo else ("HI" if p >= t.t_hi else "MID")

    dps, flips, pairs = [], 0, 0
    for r in out:
        for c in checks:
            vals = [run[c.id] for run in r["runs"] if c.id in run]
            if len(vals) < 2:
                continue
            dps += [abs(a - b) for i, a in enumerate(vals) for b in vals[i + 1:]]
            pairs += 1
            flips += len({band(c.id, v) for v in vals}) > 1
    max_dp = max(dps) if dps else None
    summary = {"contracts": len(out), "runs": runs, "checks": len(checks), "check_contract_pairs": pairs,
               "median_abs_dp": round(st.median(dps), 5) if dps else None,
               "p90_abs_dp": round(pctl(dps, 0.9), 5) if dps else None,
               "max_abs_dp": round(max_dp, 5) if max_dp is not None else None,
               "band_flip_rate": round(flips / pairs, 4) if pairs else None, "band_flips": flips,
               "deadband": round(max(0.10, 2 * (max_dp or 0)), 4),
               "deadband_rule": "max(0.10, 2 x max |dp|)", "spend_usd": round(spend, 5),
               "note": "fresh x-session-affinity per run; bands = NOT_FLAGGED (<T_lo) / mid / >=T_hi with the frozen thresholds",
               "raw": out}
    JITTER.write_text(json.dumps(summary, indent=2) + "\n")
    print(f"\njitter: median |dp| {summary['median_abs_dp']}, max {summary['max_abs_dp']}, "
          f"band flips {flips}/{pairs}, deadband {summary['deadband']}, ${spend:.4f}")


async def run_long(skipped_titles: set[str]) -> None:
    docs, _ = load(TEST_FILE, max_chars=None)
    longs = [d for d in docs if d["title"] in skipped_titles]
    checks = list(cuad_checks())
    rows = []
    async with FwClient() as fw:
        for d in longs:
            try:
                probs, u = await rune.detect(fw, checks, {"sections": d["sections"], "text": d["text"]}, str(uuid.uuid4()))
                rows.append({"title": d["title"], "chars": len(d["text"]), "p": probs, "input_tokens": u.input_tokens,
                             "server_s": u.server_s, "wall_s": u.wall_s, "cost": u.cost(config.RUNE_MODEL), "errors": u.errors,
                             "gold": {cid: g["present"] for cid, g in d["gold"].items()}})
            except Exception as e:  # noqa: BLE001
                rows.append({"title": d["title"], "chars": len(d["text"]), "exception": f"{type(e).__name__}: {str(e)[:200]}"})
            print(".", end="", flush=True)
    LONG.write_text("".join(json.dumps(r) + "\n" for r in rows))
    print(f"\nlong: {len(rows)} contracts, ${sum(r.get('cost', 0) for r in rows):.4f}")


# ------------------------------------------------------------------ metrics

def _arm_view(arm: str, r: dict | None, cid: str, t) -> dict:
    """Normalise one arm's answer for one check: pred, score, section(s), quote, status, failed."""
    if r is None or r.get("exception"):
        return {"failed": True, "pred": False, "score": None, "secs": [], "quote": None, "status": None}
    if arm in ("rune", "cascade"):
        c = r["checks"][cid]
        p = c["p"]
        if arm == "rune":
            thr = RUNE_F1_THRESHOLD.get(cid, t.t_flag)   # F1-optimal on train/tune, before ordering clamps
            return {"failed": p is None, "pred": p is not None and p >= thr, "score": p,
                    "secs": c["hint"][:3], "quote": None, "status": None}
        sec = [c["true_section"]] if c["bucket"] == "CONFIRMED" and c["true_section"] else c["hint"][:3]
        bucket, escalated = c["bucket"], c["escalated"]
        # §5.3: the stored rows were produced with escalation on; apply the M4
        # no-escalation rule (thresholds.json) so the cascade is scored as shipped
        if escalated and getattr(t, "no_escalation", False):
            bucket, escalated = "ASK_A_LAWYER", False
        return {"failed": c["reason"] == "verification_failed", "pred": bucket == "CONFIRMED",
                "flagged": bucket != "NOT_FLAGGED", "score": p, "secs": sec,
                "quote": c["quote"], "status": c["quote_status"], "escalated": escalated, "bucket": bucket}
    c = r["checks"][cid]
    return {"failed": c["failed"], "pred": bool(c["present"]), "score": None,
            "secs": [c["cited_section"]] if c["cited_section"] else [], "quote": c["quote"], "status": c["quote_status"]}


RUNE_F1_THRESHOLD: dict[str, float] = {}


def summarize(docs, skipped) -> dict:
    tune_json = json.loads((RESULTS / "tune.json").read_text())
    RUNE_F1_THRESHOLD.clear()
    RUNE_F1_THRESHOLD.update({cid: t["f1_threshold"] for cid, t in tune_json["per_check"].items() if "f1_threshold" in t})
    raw: dict[tuple[str, str], dict] = {}
    for line in RAW.read_text().splitlines():
        r = json.loads(line)
        raw[(r["title"], r["arm"])] = r          # last write wins (resumed reruns)
    for d in docs:
        if (d["title"], "cascade") in raw:
            raw[(d["title"], "rune")] = raw[(d["title"], "cascade")]
    arms = ("rune", "glm_low", "glm_think", "cascade")
    checks = list(cuad_checks())

    def arm_ok(title, arm):
        r = raw.get((title, arm))
        if r is None or r.get("exception"):
            return False
        if arm in ("glm_low", "glm_think"):
            return not all(c["failed"] for c in r["checks"].values())
        return True

    usable = [d for d in docs if all(arm_ok(d["title"], a) for a in arms)]

    def metrics(subset: list[dict]) -> dict:
        res = {}
        for arm in arms:
            per, loc = {}, {"joint_top1": 0, "joint_top3": 0, "cond_top1": 0, "cond_top3": 0, "n_joint": 0, "n_cond": 0}
            span = {"gold_pos": 0, "match": 0, "quotes": 0, "quotes_match": 0}
            for c in checks:
                t = th.thresholds_for(c.id)
                views = [_arm_view(arm, raw.get((d["title"], arm)), c.id, t) for d in subset]
                gold = [d["gold"][c.id]["present"] for d in subset]
                m = prf([v["pred"] for v in views], gold)
                scores = [v["score"] for v in views]
                if all(s is not None for s in scores) and arm in ("rune", "cascade"):
                    m["aupr"] = aupr(scores, gold)
                    m["p_at_80r_doclevel"] = precision_at_recall(scores, gold, 0.8)
                    if arm == "rune":
                        m["f1_at_0.5"] = prf([s >= 0.5 for s in scores], gold)["f1"]
                if arm == "cascade":
                    fl = prf([v.get("flagged", False) for v in views], gold)
                    m["flagged_recall"] = fl["recall"]
                    m["flagged_precision"] = fl["precision"]
                    m["fn_below_T_lo"] = sum(g and (v["score"] is not None and v["score"] < t.t_lo) for v, g in zip(views, gold))
                    esc = [(v, g) for v, g in zip(views, gold) if v.get("escalated")]
                    m["escalated_n"] = len(esc)
                    m["escalated_precision"] = (sum(g for _, g in esc) / len(esc)) if esc else None
                    # measured BEFORE the no-escalation rule was applied (the evidence for it)
                    meas = [(raw.get((d["title"], "cascade"))["checks"][c.id]["escalated"], g)
                            for d, g in zip(subset, gold)
                            if (d["title"], "cascade") in raw and not raw[(d["title"], "cascade")].get("exception")]
                    n_meas = sum(1 for e, _ in meas if e)
                    m["escalated_n_measured"] = n_meas
                    m["escalated_precision_measured"] = (sum(1 for e, g in meas if e and g) / n_meas) if n_meas else None
                    m["no_escalation"] = bool(getattr(t, "no_escalation", False))
                per[c.id] = m
                for d, v, g in zip(subset, views, gold):
                    gs = d["gold"][c.id]
                    if g and gs["sections"]:
                        loc["n_joint"] += 1
                        hit1 = v["pred"] and bool(v["secs"]) and v["secs"][0] in gs["sections"]
                        hit3 = v["pred"] and any(s in gs["sections"] for s in v["secs"][:3])
                        loc["joint_top1"] += hit1
                        loc["joint_top3"] += hit3
                        if v["pred"]:
                            loc["n_cond"] += 1
                            loc["cond_top1"] += hit1
                            loc["cond_top3"] += hit3
                    if arm != "rune":
                        if g:
                            span["gold_pos"] += 1
                            span["match"] += v["pred"] and span_match(v["quote"], gs["answers"])
                        if v["pred"] and v["quote"]:
                            span["quotes"] += 1
                            span["quotes_match"] += g and span_match(v["quote"], gs["answers"])
            macro = lambda k: _mean([m.get(k) for m in per.values()])
            entry = {"macro_f1": macro("f1"), "macro_precision": macro("precision"), "macro_recall": macro("recall"),
                     "per_check": per,
                     "location": {
                         "joint_top1": _div(loc["joint_top1"], loc["n_joint"]),
                         "joint_top3": _div(loc["joint_top3"], loc["n_joint"]) if arm in ("rune", "cascade") else None,
                         "conditional_top1": _div(loc["cond_top1"], loc["n_cond"]),
                         "conditional_top3": _div(loc["cond_top3"], loc["n_cond"]) if arm in ("rune", "cascade") else None,
                         "n_gold_positive_with_section": loc["n_joint"], "n_arm_true_positive": loc["n_cond"]}}
            if arm in ("rune", "cascade"):
                entry["macro_aupr"] = macro("aupr")
                entry["macro_p_at_80r_doclevel"] = macro("p_at_80r_doclevel")
            if arm == "rune":
                entry["macro_f1_at_0.5"] = macro("f1_at_0.5")
            if arm != "rune":
                entry["span"] = {"joint_span_recall": _div(span["match"], span["gold_pos"]),
                                 "quote_precision": _div(span["quotes_match"], span["quotes"]),
                                 "n_gold_positive": span["gold_pos"], "n_quotes": span["quotes"]}
            if arm == "cascade":
                entry["macro_flagged_recall"] = macro("flagged_recall")
                entry["fn_below_T_lo_total"] = sum(m["fn_below_T_lo"] for m in per.values())
            res[arm] = entry
        return res

    # quote verification + citation correction, costs, times, failures (per arm, all docs)
    ops = {}
    for arm in ("cascade", "glm_low", "glm_think"):
        rs = [raw.get((d["title"], arm)) for d in docs]
        ok = [r for r in rs if r and not r.get("exception")]
        statuses: dict[str, int] = {}
        for r in ok:
            for cid, c in r["checks"].items():
                if c.get("quote_status"):
                    statuses[c["quote_status"]] = statuses.get(c["quote_status"], 0) + 1
        found = sum(v for k, v in statuses.items() if k != "not_found")
        tot = sum(statuses.values())
        walls = [r["timings"].get("total_wall_s", r["timings"].get("wall_s")) for r in ok]
        servs = [r["timings"].get("total_server_s", r["timings"].get("server_s")) for r in ok]
        errs: dict[str, int] = {}
        for r in rs:
            if r is None:
                errs["not_run"] = errs.get("not_run", 0) + 1
            elif r.get("exception"):
                k = "exception: " + r["exception"].split(":")[0]
                errs[k] = errs.get(k, 0) + 1
            else:
                for e in r.get("errors", []):
                    k = e.split(":")[0] if not e.startswith("system2") else "system2: " + e.split(":")[1].strip()
                    errs[k] = errs.get(k, 0) + 1
                if arm != "cascade" and all(c["failed"] for c in r["checks"].values()):
                    errs["unparseable_after_retry"] = errs.get("unparseable_after_retry", 0) + 1
        ops[arm] = {"quote_status_counts": statuses,
                    "quote_verified_rate": _div(found, tot), "citation_corrected_rate": _div(statuses.get("corrected", 0), found),
                    "cost_per_contract_mean": _mean([r["cost"] for r in ok]), "cost_total": round(sum(r.get("cost", 0) for r in rs if r), 5),
                    "server_s_median": _med(servs), "server_s_p90": pctl(servs, 0.9),
                    "wall_s_median": _med(walls), "wall_s_p90": pctl(walls, 0.9),
                    "failures": errs, "contracts_ok": len(ok)}
    casc_ok = [raw[(d["title"], "cascade")] for d in docs if arm_ok(d["title"], "cascade")]
    rune_p1 = [r["rune_pass1_server_s"] for r in casc_ok]
    ops["rune"] = {"pass1_server_s_median": _med(rune_p1), "pass1_server_s_p90": pctl(rune_p1, 0.9),
                   "pass1_cost_mean": _mean([r["rune_cost"] for r in casc_ok]),
                   "note": "Rune-alone arm reuses the cascade's own Pass 1 + Pass 2 calls"}

    # calibration of Rune p over all (contract, CUAD check) pairs; Platt fitted on TRAIN if needed
    sc, gd = [], []
    for r in casc_ok:
        d = next(x for x in docs if x["title"] == r["title"])
        for c in checks:
            p = r["checks"][c.id]["p"]
            if p is not None:
                sc.append(p)
                gd.append(d["gold"][c.id]["present"])
    cal = {"raw": calibration(sc, gd)}
    if cal["raw"]["ece_quantile10"] > 0.08 or cal["raw"]["ece_fixed10"] > 0.08:
        tr_docs, _ = load(TRAIN_FILE)
        trows = {json.loads(l)["title"]: json.loads(l) for l in TUNE_RAW.read_text().splitlines()}
        ts, tg = [], []
        for d in tr_docs:
            r = trows.get(d["title"])
            if not r or "p" not in r:
                continue
            for c in checks:
                if c.id in r["p"]:
                    ts.append(r["p"][c.id])
                    tg.append(d["gold"][c.id]["present"])
        a, b = fit_platt(ts, tg)
        cal["platt"] = {"a": round(a, 4), "b": round(b, 4), "fitted_on": "CUAD train (all 12 checks pooled)"}
        cal["calibrated"] = calibration([apply_platt(p, a, b) for p in sc], gd)

    spend = {arm: ops[arm]["cost_total"] for arm in ("cascade", "glm_low", "glm_think")}
    tune_spend = json.loads((RESULTS / "tune.json").read_text()).get("spend_usd", 0)
    jit = json.loads(JITTER.read_text()) if JITTER.exists() else None
    longs = [json.loads(l) for l in LONG.read_text().splitlines()] if LONG.exists() else []
    summary = {
        "dataset": "CUAD test.json (lawyer-supervised labels, CC BY 4.0)",
        "contracts_total": len(docs) + len(skipped), "contracts_benchmarked": len(docs),
        "skipped_over_120k_chars": skipped, "cap_note": "120,000 characters is our cost / section-density choice, not Rune's 256K-token context",
        "checks": [c.id for c in checks],
        "thresholds_source": th.provenance().get("source"),
        "usable_subset_n": len(usable),
        "metrics_common_subset": metrics(usable),
        "metrics_all_errors_as_misses": metrics(docs),
        "ops": ops, "calibration": cal,
        "jitter": {k: v for k, v in jit.items() if k != "raw"} if jit else None,
        "long_contracts": [{k: r.get(k) for k in ("title", "chars", "input_tokens", "server_s", "cost", "exception")} for r in longs],
        "spend_usd": {"tune_train": tune_spend, **spend,
                      "jitter": jit.get("spend_usd") if jit else 0,
                      "long": round(sum(r.get("cost", 0) or 0 for r in longs), 5)},
    }
    summary["spend_usd"]["total"] = round(sum(v for v in summary["spend_usd"].values() if isinstance(v, (int, float))), 4)
    SUMMARY.write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 4) if xs else None


def _med(xs):
    xs = [x for x in xs if x is not None]
    return round(st.median(xs), 4) if xs else None


def _div(a, b):
    return round(a / b, 4) if b else None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--jitter", action="store_true")
    ap.add_argument("--long", action="store_true")
    ap.add_argument("--summarize", action="store_true")
    ap.add_argument("--limit", type=int, default=None, help="dry run on the first N contracts")
    args = ap.parse_args()
    _require_frozen()
    RESULTS.mkdir(parents=True, exist_ok=True)
    docs, skipped = load(TEST_FILE)
    if args.limit:
        docs = docs[: args.limit]
    if args.jitter:
        asyncio.run(run_jitter(docs))
    elif args.long:
        asyncio.run(run_long({s["title"] for s in skipped}))
    elif not args.summarize:
        asyncio.run(run_all(docs))
    s = summarize(docs, skipped)
    c, a = s["metrics_common_subset"], s["metrics_all_errors_as_misses"]
    print(f"usable {s['usable_subset_n']}/{len(docs)}; spend {s['spend_usd']}")
    for arm in ("rune", "glm_low", "glm_think", "cascade"):
        print(f"  {arm:9} F1 common {c[arm]['macro_f1']}  all {a[arm]['macro_f1']}  loc joint top1 {c[arm]['location']['joint_top1']}")


if __name__ == "__main__":
    main()
