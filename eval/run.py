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
import math
import statistics as st
import sys
import time
import uuid

from app import config, rune, thresholds as th
from app.checks import all_checks, by_id, cuad_checks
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
PATCH = RESULTS / "test_band_patch.jsonl"   # GLM for test rows that entered the band after safe rounding (M4.1)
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
    # no GLM time limit here: the benchmark is unchanged by the product's 45 s limit
    # (its thinking arm has a p90 of 95 s; the limit is pipeline-only, M8)
    r = await analyze(fw, doc, all_checks(), with_numbers=False, glm_limit_s=None)  # scores detection only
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
    try:
        res, _ = await verify_checks(fw, list(cuad_checks()), doc, str(uuid.uuid4()), usage=u, reasoning_effort=effort)
    except Exception as e:  # noqa: BLE001 - keep the spend of any attempt that did complete (review #11)
        return {"exception": f"{type(e).__name__}: {str(e)[:300]}", "cost": round(u.cost(config.GLM_MODEL), 6),
                "errors": u.errors}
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
    data = {"runs": runs, "spend_usd": round(spend, 5), "raw": out}
    data.update(jitter_stats(out))
    JITTER.write_text(json.dumps(data, indent=2) + "\n")
    print(f"\njitter: p95 |dp| {data['p95_abs_dp']}, max {data['max_abs_dp']}, deadband {data['deadband']}, ${spend:.4f}")


DEADBAND_FLOOR = 0.10


def jitter_stats(raw: list[dict]) -> dict:
    """Statistics over ALL pairwise run differences (n contracts x checks x C(runs,2)).
    Deadband rule (M4.1): max(0.10, 2 x pairwise p95 |dp|)."""
    checks = list(all_checks())

    def band(cid, p):
        t = th.thresholds_for(cid)
        return "NF" if p < t.t_lo else ("HI" if p >= t.t_hi else "MID")

    dps, ranges, swings, flips, triples = [], [], [], 0, 0
    for r in raw:
        for c in checks:
            vals = [run[c.id] for run in r["runs"] if c.id in run]
            if len(vals) < 2:
                continue
            dps += [abs(a - b) for i, a in enumerate(vals) for b in vals[i + 1:]]
            rng = max(vals) - min(vals)
            ranges.append(rng)
            swings.append({"title": r["title"], "check": c.id, "values": [round(v, 4) for v in vals], "range": round(rng, 4)})
            triples += 1
            flips += len({band(c.id, v) for v in vals}) > 1
    p95 = pctl(dps, 0.95)
    swings.sort(key=lambda s: -s["range"])
    return {
        "contracts": len(raw), "checks": len(checks), "check_contract_triples": triples,
        "pairwise_differences": len(dps),
        "median_abs_dp": round(st.median(dps), 5) if dps else None,
        "p90_abs_dp": round(pctl(dps, 0.90), 5) if dps else None,
        "p95_abs_dp": round(p95, 5) if dps else None,
        "p99_abs_dp": round(pctl(dps, 0.99), 5) if dps else None,
        "max_abs_dp": round(max(dps), 5) if dps else None,
        "range_p95": round(pctl(ranges, 0.95), 5) if ranges else None,
        "band_flips": flips, "band_flip_rate": round(flips / triples, 4) if triples else None,
        "largest_swings": swings[:6],
        "deadband": round(max(DEADBAND_FLOOR, 2 * (p95 or 0)), 4),
        "deadband_rule": "max(0.10, 2 x pairwise p95 |dp|)",
        "note": "fresh x-session-affinity per run; bands = NOT_FLAGGED (<T_lo) / mid / >=T_hi with the current thresholds",
    }


async def run_band_patch(docs) -> None:
    """M4.1: safe rounding lowered T_lo by one 1e-4 step on four checks, so cascade rows whose
    stored bucket is NOT_FLAGGED but whose p is now >= T_lo never got a GLM verdict. Make ONE
    GLM-low call per affected contract for exactly those checks (the cascade would have put
    them in its single call), verify quotes, and store the result in a separate patch file."""
    raw = {}
    for line in RAW.read_text().splitlines():
        r = json.loads(line)
        if r["arm"] == "cascade" and not r.get("exception"):
            raw[r["title"]] = r
    done = set()
    if PATCH.exists():
        done = {(json.loads(l)["title"], json.loads(l)["check"]) for l in PATCH.read_text().splitlines()}
    by_title = {d["title"]: d for d in docs}
    todo: dict[str, list[str]] = {}
    for title, r in raw.items():
        for cid, c in r["checks"].items():
            if (c["reason"] == "below_review_threshold" and c["p"] is not None
                    and c["p"] >= th.thresholds_for(cid).t_lo and (title, cid) not in done):
                todo.setdefault(title, []).append(cid)
    print(f"band patch: {sum(len(v) for v in todo.values())} rows in {len(todo)} contracts")
    async with FwClient() as fw:
        for title, cids in todo.items():
            d = by_title[title]
            u = FwUsage()
            res, _ = await verify_checks(fw, [by_id()[c] for c in cids], {"sections": d["sections"], "text": d["text"]},
                                         str(uuid.uuid4()), usage=u)
            cost = u.cost(config.GLM_MODEL)
            with PATCH.open("a") as f:
                for cid in cids:
                    g = res[cid]
                    qc = check_quote(g.quote, g.section, d["sections"]) if (not g.failed and g.present) else None
                    f.write(json.dumps({"title": title, "check": cid, "failed": g.failed,
                                        "present": None if g.failed else g.present, "cited_section": g.section,
                                        "quote": g.quote if (not g.failed and g.present) else None,
                                        "quote_status": qc.status if qc else None,
                                        "true_section": qc.true_section if qc else None,
                                        "cost": round(cost / len(cids), 6)}) + "\n")
            print(".", end="", flush=True)
    print()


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

# Cascade scoring policies. All re-bucket the stored raw fields (p, GLM present /
# failed, quote status) with app.bucket.bucket() and the CURRENT T_* thresholds;
# they differ only in which checks have no_escalation.
#   cascade        primary: thresholds frozen before test, no no_escalation
#   cascade_val    shipped: no_escalation fitted on train/val (eval/escalation.py)
#   cascade_retro  retrospective upper bound: no_escalation fitted on TEST in M4 (leaks; labelled)
RETRO_TEST_FIT = ["CUAD_UNCAPPED_LIABILITY", "CUAD_IP_OWNERSHIP_ASSIGNMENT", "CUAD_NON_COMPETE", "CUAD_EXCLUSIVITY",
                  "CUAD_TERMINATION_FOR_CONVENIENCE", "CUAD_LIQUIDATED_DAMAGES", "CUAD_NOTICE_PERIOD_TO_TERMINATE_RENEWAL"]
FOUND = ("verified", "approx", "corrected")
RUNE_F1_THRESHOLD: dict[str, float] = {}


class _G:
    def __init__(self, present, failed):
        self.present, self.failed = present, failed


class _Q:
    def __init__(self, found):
        self.found = found


def rebucket(c: dict, cid: str, no_esc: set[str]) -> tuple[str, str, bool]:
    """Recompute (bucket, reason, escalated) for a stored cascade row."""
    from app.bucket import bucket
    t = th.thresholds_for(cid)
    t.no_escalation = cid in no_esc
    p = c["p"]
    if c["present"] is None:
        g = _G(False, True) if c["reason"] in ("verification_failed",) else None
    else:
        g = _G(bool(c["present"]), False)
    qc = _Q(c["quote_status"] in FOUND) if c["quote_status"] else None
    return bucket(by_id()[cid], p, g, qc, t)


def _arm_view(arm: str, r: dict | None, cid: str, no_esc: set[str] | None = None) -> dict:
    """Normalise one arm's answer for one check. secs_raw = the section the model
    cited; secs_ver = the section after verify.py (quote found in the text)."""
    t = th.thresholds_for(cid)
    if r is None or r.get("exception"):
        return {"failed": True, "pred": False, "score": None, "secs_raw": [], "secs_ver": [], "quote": None}
    c = r["checks"][cid]
    if arm == "rune":
        p = c["p"]
        thr = RUNE_F1_THRESHOLD.get(cid, t.t_flag)   # F1-optimal on train/tune
        return {"failed": p is None, "pred": p is not None and p >= thr, "score": p,
                "secs_raw": c["hint"][:3], "secs_ver": c["hint"][:3], "quote": None}
    if arm.startswith("cascade"):
        b, reason, esc = rebucket(c, cid, no_esc or set())
        found = c["quote_status"] in FOUND
        return {"failed": reason == "verification_failed", "pred": b == "CONFIRMED",
                "flagged": b != "NOT_FLAGGED", "score": c["p"], "bucket": b, "reason": reason, "escalated": esc,
                "mid_verified": (c["p"] is not None and t.t_lo <= c["p"] < t.t_hi and bool(c["present"]) and found),
                "secs_raw": [c["cited_section"]] if c["cited_section"] else [],
                "secs_ver": [c["true_section"]] if (found and c["true_section"]) else [],
                "quote": c["quote"]}
    found = c["quote_status"] in FOUND
    return {"failed": c["failed"], "pred": bool(c["present"]), "score": None,
            "secs_raw": [c["cited_section"]] if c["cited_section"] else [],
            "secs_ver": [c["true_section"]] if (found and c["true_section"]) else [],
            "quote": c["quote"]}


def _load_raw(docs) -> dict:
    raw: dict[tuple[str, str], dict] = {}
    for line in RAW.read_text().splitlines():
        r = json.loads(line)
        raw[(r["title"], r["arm"])] = r          # last write wins (resumed reruns)
    if PATCH.exists():
        for line in PATCH.read_text().splitlines():
            pr = json.loads(line)
            r = raw.get((pr["title"], "cascade"))
            if r and not r.get("exception"):
                c = r["checks"][pr["check"]]
                c.update({k: pr[k] for k in ("cited_section", "quote", "quote_status", "true_section")})
                c["present"] = pr["present"]
                c["reason"] = "verification_failed" if pr["failed"] else "patched_glm"
                r["cost"] = r.get("cost", 0) + pr.get("cost", 0)
                r.setdefault("band_patched", []).append(pr["check"])
    for d in docs:
        if (d["title"], "cascade") in raw:
            for alias in ("rune", "cascade_val", "cascade_retro"):
                raw[(d["title"], alias)] = raw[(d["title"], "cascade")]
    return raw


def summarize(docs, skipped) -> dict:
    tune_json = json.loads((RESULTS / "tune.json").read_text())
    RUNE_F1_THRESHOLD.clear()
    RUNE_F1_THRESHOLD.update({cid: t["f1_threshold"] for cid, t in tune_json["per_check"].items() if "f1_threshold" in t})
    raw = _load_raw(docs)
    checks = list(cuad_checks())
    val_fit = {cid for cid in (c.id for c in checks) if th.load()["per_check"].get(cid, {}).get("no_escalation")}
    policies = {"cascade": set(), "cascade_val": val_fit, "cascade_retro": set(RETRO_TEST_FIT)}
    arms = ("rune", "glm_low", "glm_think", "cascade", "cascade_val", "cascade_retro")

    # sanity: the primary policy must reproduce the buckets the pipeline stored at run time
    mismatch = sum(1 for d in docs if (d["title"], "cascade") in raw and not raw[(d["title"], "cascade")].get("exception")
                   for c in checks
                   if raw[(d["title"], "cascade")]["checks"][c.id]["reason"] != "patched_glm"
                   and rebucket(raw[(d["title"], "cascade")]["checks"][c.id], c.id, set())[0]
                   != raw[(d["title"], "cascade")]["checks"][c.id]["bucket"])
    band_patched = sum(len(raw[(d["title"], "cascade")].get("band_patched", [])) for d in docs
                       if (d["title"], "cascade") in raw)

    def arm_ok(title, arm):
        r = raw.get((title, arm))
        if r is None or r.get("exception"):
            return False
        if arm in ("glm_low", "glm_think"):
            return not all(c["failed"] for c in r["checks"].values())
        return True

    usable = [d for d in docs if all(arm_ok(d["title"], a) for a in ("rune", "glm_low", "glm_think", "cascade"))]

    def metrics(subset: list[dict]) -> dict:
        res = {}
        for arm in arms:
            no_esc = policies.get(arm)
            per = {}
            loc = {k: 0 for k in ("n_joint", "n_cond", "raw_j1", "raw_j3", "raw_c1", "raw_c3", "ver_j1", "ver_c1")}
            span = {"gold_pos": 0, "match": 0, "quotes": 0, "quotes_match": 0}
            for c in checks:
                t = th.thresholds_for(c.id)
                views = [_arm_view(arm, raw.get((d["title"], arm)), c.id, no_esc) for d in subset]
                gold = [d["gold"][c.id]["present"] for d in subset]
                m = prf([v["pred"] for v in views], gold)
                scores = [v["score"] for v in views]
                if arm in ("rune", "cascade") and all(s is not None for s in scores):
                    m["aupr"] = aupr(scores, gold)
                    m["p_at_80r_doclevel"] = precision_at_recall(scores, gold, 0.8)
                    if arm == "rune":
                        m["f1_at_0.5"] = prf([s >= 0.5 for s in scores], gold)["f1"]
                if arm.startswith("cascade"):
                    fl = prf([v.get("flagged", False) for v in views], gold)
                    m["flagged_recall"], m["flagged_precision"] = fl["recall"], fl["precision"]
                    m["fn_below_T_lo"] = sum(g and v["score"] is not None and v["score"] < t.t_lo for v, g in zip(views, gold))
                    esc = [g for v, g in zip(views, gold) if v.get("escalated")]
                    m["escalated_n"] = len(esc)
                    m["escalated_precision"] = (sum(esc) / len(esc)) if esc else None
                    mid = [g for v, g in zip(views, gold) if v.get("mid_verified")]
                    m["mid_band_verified_n"] = len(mid)
                    m["mid_band_verified_precision"] = (sum(mid) / len(mid)) if mid else None
                    m["no_escalation"] = c.id in (no_esc or set())
                per[c.id] = m
                for d, v, g in zip(subset, views, gold):
                    gs = d["gold"][c.id]
                    if g and gs["sections"]:
                        loc["n_joint"] += 1
                        r1 = v["pred"] and bool(v["secs_raw"]) and v["secs_raw"][0] in gs["sections"]
                        r3 = v["pred"] and any(s in gs["sections"] for s in v["secs_raw"][:3])
                        v1 = v["pred"] and bool(v["secs_ver"]) and v["secs_ver"][0] in gs["sections"]
                        loc["raw_j1"] += r1
                        loc["raw_j3"] += r3
                        loc["ver_j1"] += v1
                        if v["pred"]:
                            loc["n_cond"] += 1
                            loc["raw_c1"] += r1
                            loc["raw_c3"] += r3
                            loc["ver_c1"] += v1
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
                         "raw_joint_top1": _div(loc["raw_j1"], loc["n_joint"]),
                         "raw_conditional_top1": _div(loc["raw_c1"], loc["n_cond"]),
                         "verified_joint_top1": _div(loc["ver_j1"], loc["n_joint"]) if arm != "rune" else None,
                         "verified_conditional_top1": _div(loc["ver_c1"], loc["n_cond"]) if arm != "rune" else None,
                         "raw_joint_top3": _div(loc["raw_j3"], loc["n_joint"]) if arm == "rune" else None,
                         "raw_conditional_top3": _div(loc["raw_c3"], loc["n_cond"]) if arm == "rune" else None,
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
            if arm.startswith("cascade"):
                entry["macro_flagged_recall"] = macro("flagged_recall")
                entry["fn_below_T_lo_total"] = sum(m["fn_below_T_lo"] for m in per.values())
                entry["no_escalation_checks"] = sorted(no_esc or [])
            res[arm] = entry
        return res

    # ops: quote verification, cost, time, failures (ALL contracts; denominators stated in the report)
    ops = {}
    for arm in ("cascade", "glm_low", "glm_think"):
        rs = [raw.get((d["title"], arm)) for d in docs]
        answered = [r for r in rs if r and not r.get("exception")]
        statuses: dict[str, int] = {}
        for r in answered:
            for cid, c in r["checks"].items():
                if cid.startswith("CUAD_") and c.get("quote_status"):
                    statuses[c["quote_status"]] = statuses.get(c["quote_status"], 0) + 1
        found = sum(v for k, v in statuses.items() if k != "not_found")
        tot = sum(statuses.values())
        walls = [r["timings"].get("total_wall_s", r["timings"].get("wall_s")) for r in answered]
        servs = [r["timings"].get("total_server_s", r["timings"].get("server_s")) for r in answered]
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
        ops[arm] = {"quote_status_counts": statuses, "quotes_total": tot, "quotes_found": found,
                    "quote_verified_rate": _div4(found, tot), "citation_corrected_rate": _div4(statuses.get("corrected", 0), found),
                    "cost_per_contract_mean": _mean([r["cost"] for r in answered]),
                    "cost_total": round(sum(r.get("cost", 0) for r in rs if r), 5),
                    "server_s_median": _med(servs), "server_s_p90": pctl(servs, 0.9),
                    "wall_s_median": _med(walls), "wall_s_p90": pctl(walls, 0.9),
                    "failures": errs, "contracts": len(docs),
                    "contracts_usable": sum(arm_ok(d["title"], arm) for d in docs),
                    "contracts_answered_http_ok": len(answered),
                    "checks_run": 18 if arm == "cascade" else 12}
    casc_ok = [raw[(d["title"], "cascade")] for d in docs if arm_ok(d["title"], "cascade")]
    p1s = [r["rune_pass1_server_s"] for r in casc_ok]
    p1w = [r["timings"].get("pass1_wall_s") for r in casc_ok]
    ops["rune"] = {"pass1_server_s_median": _med(p1s), "pass1_server_s_p90": pctl(p1s, 0.9),
                   "pass1_wall_s_median": _med(p1w), "pass1_wall_s_p90": pctl(p1w, 0.9),
                   "pass1_cost_mean": _mean([r["rune_cost"] for r in casc_ok]), "checks_run": 18,
                   "note": "Rune-alone arm reuses the cascade's own Pass 1 + Pass 2 calls"}

    # calibration of Rune p over all (contract, CUAD check) pairs
    sc, gd = [], []
    for r in casc_ok:
        d = next(x for x in docs if x["title"] == r["title"])
        for c in checks:
            p = r["checks"][c.id]["p"]
            if p is not None:
                sc.append(p)
                gd.append(d["gold"][c.id]["present"])
    cal = {"raw": calibration(sc, gd), "platt_rule": "fit Platt on train only if raw ECE > 0.08 (checked on the test scores)"}
    mid = [(p, g) for p, g in zip(sc, gd) if 0.5 <= p < 0.9]
    cal["mid_band_0.5_0.9"] = {"n": len(mid), "mean_p": _mean([p for p, _ in mid]),
                               "frac_positive": _div(sum(g for _, g in mid), len(mid))}
    # quantisation check on UNROUNDED scores (the cascade rows store p rounded to 4 decimals)
    unrounded = [v for line in TUNE_RAW.read_text().splitlines() for v in (json.loads(line).get("p") or {}).values()]
    quant = [abs(8 * math.log(p / (1 - p)) - round(8 * math.log(p / (1 - p)))) < 1e-6 for p in unrounded if 0 < p < 1]
    cal["logit_eighths_share"] = _div(sum(quant), len(quant))
    cal["logit_eighths_source"] = f"{len(quant)} unrounded Rune Pass-1 scores on CUAD train"
    if cal["raw"]["ece_quantile10"] > 0.08 or cal["raw"]["ece_fixed10"] > 0.08:
        tr_docs, _ = load(TRAIN_FILE)
        trows = {json.loads(l)["title"]: json.loads(l) for l in TUNE_RAW.read_text().splitlines()}
        ts, tg = [], []
        for d in tr_docs:
            r = trows.get(d["title"])
            if r and "p" in r:
                for c in checks:
                    if c.id in r["p"]:
                        ts.append(r["p"][c.id])
                        tg.append(d["gold"][c.id]["present"])
        a, b = fit_platt(ts, tg)
        cal["platt"] = {"a": round(a, 4), "b": round(b, 4), "fitted_on": "CUAD train (all 12 checks pooled)"}
        cal["calibrated"] = calibration([apply_platt(p, a, b) for p in sc], gd)

    # error analysis: Uncapped Liability high-confidence cascade "false positives" (CUAD gold untouched)
    ul = "CUAD_UNCAPPED_LIABILITY"
    t_ul = th.thresholds_for(ul)
    ul_fp = []
    for d in usable:
        c = raw[(d["title"], "cascade")]["checks"][ul]
        if c["p"] is not None and c["p"] >= t_ul.t_hi and not d["gold"][ul]["present"] and c["present"]:
            ul_fp.append({"title": d["title"], "p": round(c["p"], 4), "quote": (c["quote"] or "")[:240],
                          "quote_status": c["quote_status"]})

    # long contracts (> 120K chars): Rune alone, from long_raw.jsonl
    longs = [json.loads(l) for l in LONG.read_text().splitlines()] if LONG.exists() else []
    long_m = None
    ok_long = [r for r in longs if not r.get("exception") and r.get("gold")]
    if ok_long:
        long_m = {"contracts": len(ok_long), "chars_min": min(r["chars"] for r in ok_long),
                  "chars_max": max(r["chars"] for r in ok_long),
                  "input_tokens_max": max(r["input_tokens"] for r in ok_long),
                  "server_s_median": _med([r["server_s"] for r in ok_long]),
                  "server_s_max": round(max(r["server_s"] for r in ok_long), 3)}
        for label, thr_of in (("at_0.5", lambda cid: 0.5), ("at_train_f1_threshold", lambda cid: RUNE_F1_THRESHOLD.get(cid, 0.5))):
            per_f1, tp = [], {"tp": 0, "fp": 0, "fn": 0}
            for c in checks:
                pred = [r["p"].get(c.id, 0) >= thr_of(c.id) for r in ok_long]
                g = [r["gold"][c.id] for r in ok_long]
                m = prf(pred, g)
                per_f1.append(m["f1"])
                for k in tp:
                    tp[k] += m[k]
            micro = 2 * tp["tp"] / (2 * tp["tp"] + tp["fp"] + tp["fn"]) if tp["tp"] else 0.0
            long_m[label] = {"micro_f1": round(micro, 4), "macro_f1": _mean(per_f1), **tp}

    jit = json.loads(JITTER.read_text()) if JITTER.exists() else None
    if jit:   # recompute stats from the stored raw runs (no re-run), and persist them
        jit.update(jitter_stats(jit["raw"]))
        for stale in ("check_contract_pairs",):
            jit.pop(stale, None)
        JITTER.write_text(json.dumps(jit, indent=2) + "\n")

    esc_val = json.loads((RESULTS / "escalation_val.json").read_text()) if (RESULTS / "escalation_val.json").exists() else None
    spend = {arm: ops[arm]["cost_total"] for arm in ("cascade", "glm_low", "glm_think")}
    summary = {
        "dataset": "CUAD test.json (lawyer-supervised labels, CC BY 4.0)",
        "contracts_total": len(docs) + len(skipped), "contracts_benchmarked": len(docs),
        "skipped_over_120k_chars": skipped,
        "cap_note": "120,000 characters is our cost / section-density choice, not Rune's 256K-token context",
        "checks": [c.id for c in checks],
        "thresholds_source": th.provenance().get("source"),
        "no_escalation_source": th.provenance().get("no_escalation_source"),
        "rebucket_mismatches_primary": mismatch,
        "band_patched_rows": band_patched,
        "usable_subset_n": len(usable),
        "metrics_common_subset": metrics(usable),
        "metrics_all_errors_as_misses": metrics(docs),
        "ops": ops, "calibration": cal,
        "uncapped_liability_high_confidence_fp": ul_fp,
        "long_contracts": [{k: r.get(k) for k in ("title", "chars", "input_tokens", "server_s", "cost", "exception")} for r in longs],
        "long_contracts_metrics": long_m,
        "jitter": {k: v for k, v in jit.items() if k != "raw"} if jit else None,
        "escalation_val": esc_val,
        "spend_usd": {"tune_train": tune_json.get("spend_usd", 0), **spend,
                      "escalation_val": esc_val.get("spend_usd") if esc_val else 0,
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


def _div4(a, b):
    return round(a / b, 6) if b else None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--jitter", action="store_true")
    ap.add_argument("--long", action="store_true")
    ap.add_argument("--patch-band", action="store_true")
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
    elif args.patch_band:
        asyncio.run(run_band_patch(docs))
    elif args.long:
        asyncio.run(run_long({s["title"] for s in skipped}))
    elif not args.summarize:
        asyncio.run(run_all(docs))
    s = summarize(docs, skipped)
    c, a = s["metrics_common_subset"], s["metrics_all_errors_as_misses"]
    print(f"usable {s['usable_subset_n']}/{len(docs)}; spend {s['spend_usd']}")
    for arm in ("rune", "glm_low", "glm_think", "cascade", "cascade_val", "cascade_retro"):
        print(f"  {arm:13} F1 common {c[arm]['macro_f1']}  all {a[arm]['macro_f1']}  "
              f"loc raw/verified joint top1 {c[arm]['location']['raw_joint_top1']}/{c[arm]['location']['verified_joint_top1']}")


if __name__ == "__main__":
    main()
