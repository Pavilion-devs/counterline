"""Tune per-check thresholds on CUAD TRAIN only (Rune Pass 1 only: no GLM, no Pass 2).

    .venv/bin/python -m eval.tune            # runs Rune on train (resumable), fits, writes thresholds.json
    .venv/bin/python -m eval.tune --fit-only # refit from cached scores

Threshold rules (with the M4 amendment, decided Dec 18):
  T_lo   = min(highest threshold reaching target recall (>= 0.90 high severity, >= 0.85 otherwise), 0.15)
           Rune's scores are near 0/1, so the uncapped rule sat on the tune-set edge (~0.95)
           and 6 of 12 checks missed their recall target on val; capped, 10 of 12 meet it.
  T_hi   = lowest threshold reaching precision >= 0.90
  T_flag = F1-maximising threshold
  T_gate = min(0.15, T_lo);   0 < T_gate <= T_lo <= T_flag <= T_hi < 1
Fit on the 80% tune split, checked on the 20% val split, frozen with split names.
Test data is never read here.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import uuid

from app import config, rune
from app.checks import all_checks, cuad_checks
from app.fw import FwClient

from .cuad import RESULTS, TRAIN_FILE, load, prf, split_train

RAW = RESULTS / "train_rune_pass1.jsonl"
OUT = RESULTS / "tune.json"
TH_PATH = config.ROOT / "app" / "thresholds.json"
FLOOR, CEIL = 1e-4, 0.999
T_LO_CAP = 0.15
RECALL_TARGET = {"high": 0.90, "med": 0.85, "low": 0.85}
PRECISION_TARGET = 0.90
FREELANCER = {"T_gate": 0.15, "T_lo": 0.3, "T_flag": 0.5, "T_hi": 0.7}
CONCURRENCY = 8


async def score_train(docs: list[dict]) -> dict[str, dict]:
    done: dict[str, dict] = {}
    if RAW.exists():
        for line in RAW.read_text().splitlines():
            r = json.loads(line)
            if not r.get("error"):
                done[r["title"]] = r
    todo = [d for d in docs if d["title"] not in done]
    print(f"train: {len(docs)} contracts, {len(done)} cached, {len(todo)} to score")
    checks = list(cuad_checks())
    sem = asyncio.Semaphore(CONCURRENCY)
    spend = sum(r.get("cost", 0) for r in done.values())

    async with FwClient() as fw:
        async def one(d):
            nonlocal spend
            async with sem:
                doc = {"sections": d["sections"], "text": d["text"]}
                try:
                    probs, u = await rune.detect(fw, checks, doc, str(uuid.uuid4()))
                    r = {"title": d["title"], "p": probs, "server_s": u.server_s, "wall_s": u.wall_s,
                         "cost": u.cost(config.RUNE_MODEL), "errors": u.errors}
                except Exception as e:  # noqa: BLE001
                    r = {"title": d["title"], "error": f"{type(e).__name__}: {str(e)[:200]}"}
                spend += r.get("cost", 0)
                with RAW.open("a") as f:
                    f.write(json.dumps(r) + "\n")
                done[d["title"]] = r
                print(".", end="", flush=True)

        await asyncio.gather(*(one(d) for d in todo))
    print(f"\ntrain scoring spend so far: ${spend:.4f}")
    return done


def _candidates(scores: list[float]) -> list[float]:
    grid = {round(x / 1000, 3) for x in range(1, 1000)}
    return sorted({min(max(s, FLOOR), CEIL) for s in scores} | grid | {FLOOR})


def fit_check(scores: list[float], gold: list[bool], severity: str) -> dict:
    cands = _candidates(scores)
    target = RECALL_TARGET[severity]

    def stats(t):
        return prf([s >= t for s in scores], gold)

    t_lo_literal = next((t for t in reversed(cands) if (stats(t)["recall"] or 0) >= target), FLOOR)
    t_lo = min(t_lo_literal, T_LO_CAP)
    t_hi_hit = next((t for t in cands if stats(t)["tp"] and (stats(t)["precision"] or 0) >= PRECISION_TARGET), None)
    t_hi = t_hi_hit if t_hi_hit is not None else CEIL
    f1_threshold = max(cands, key=lambda t: (stats(t)["f1"] or 0.0, -abs(t - 0.5)))
    t_flag = f1_threshold
    notes = []
    if t_lo < t_lo_literal:
        notes.append(f"T_lo capped at {T_LO_CAP} (uncapped rule gave {_floor4(t_lo_literal)})")
    if t_hi_hit is None:
        notes.append("precision target never reached on tune; T_hi set to ceiling "
                     "(before the val-fit no_escalation, the mid band escalated everything)")
    if t_lo > t_hi:
        notes.append(f"T_lo {t_lo} > T_hi {t_hi}: T_hi raised to T_lo (no mid band)")
        t_hi = t_lo
    # Round each threshold in its SAFE direction (review #3): Rune's scores are
    # quantised (sigmoid(k/8)), so a score sitting exactly on T_lo must stay >= T_lo
    # after rounding. Lower bounds round down, upper bounds round up.
    t_lo = max(FLOOR, _floor4(t_lo))
    t_hi = min(CEIL, max(_ceil4(t_hi), t_lo))
    t_flag = min(max(round(t_flag, 4), t_lo), t_hi)
    t_gate = min(0.15, t_lo)
    return {"T_gate": t_gate, "T_lo": t_lo, "T_flag": t_flag,
            "T_hi": t_hi, "T_lo_uncapped": _floor4(t_lo_literal),
            "f1_threshold": max(FLOOR, _floor4(f1_threshold)), "notes": notes}


def _floor4(x: float) -> float:
    return math.floor(x * 10_000) / 10_000


def _ceil4(x: float) -> float:
    return math.ceil(x * 10_000) / 10_000


def evaluate(th: dict, scores: list[float], gold: list[bool]) -> dict:
    lo = prf([s >= th["T_lo"] for s in scores], gold)
    hi = prf([s >= th["T_hi"] for s in scores], gold)
    fl = prf([s >= th["T_flag"] for s in scores], gold)
    return {"n": len(gold), "positives": sum(gold),
            "recall_at_T_lo": lo["recall"], "precision_at_T_hi": hi["precision"], "f1_at_T_flag": fl["f1"],
            "mid_band_share": sum(th["T_lo"] <= s < th["T_hi"] for s in scores) / len(scores) if scores else None}


def fit(rows: dict[str, dict], tune_docs: list[dict], val_docs: list[dict]) -> dict:
    out = {"per_check": {}, "tune": {}, "val": {}}
    for c in cuad_checks():
        def xy(docs):
            pairs = [(rows[d["title"]]["p"].get(c.id), d["gold"][c.id]["present"])
                     for d in docs if d["title"] in rows and "p" in rows[d["title"]]]
            pairs = [(p, g) for p, g in pairs if p is not None]
            return [p for p, _ in pairs], [g for _, g in pairs]
        s_t, g_t = xy(tune_docs)
        s_v, g_v = xy(val_docs)
        th = fit_check(s_t, g_t, c.severity)
        out["per_check"][c.id] = th
        out["tune"][c.id] = evaluate(th, s_t, g_t)
        out["val"][c.id] = evaluate(th, s_v, g_v)
    return out


def write_thresholds(fitted: dict, n_tune: int, n_val: int) -> None:
    keys = ("T_gate", "T_lo", "T_flag", "T_hi")
    per = {cid: {k: th[k] for k in keys} for cid, th in fitted["per_check"].items()}
    # freelancer checks: fixed untuned defaults. No other per-check flags are carried
    # over: no_escalation is (re)fitted on train/val by eval/escalation.py after this.
    for c in all_checks():
        if c.id.startswith("FRN_"):
            per[c.id] = dict(FREELANCER)
    data = {
        "provisional": False,
        "source": (f"Tuned by eval/tune.py on CUAD train only (train_separate_questions.json, contracts <= 120,000 chars): "
                   f"fit on the 'tune' split (n={n_tune}), checked on the 'val' split (n={n_val}); "
                   "deterministic 80/20 split by title hash. Rune Pass 1 scores only. "
                   f"T_lo = min(highest threshold reaching the recall target, {T_LO_CAP}) (M4 amendment). "
                   "Rounded in the safe direction (T_lo down, T_hi up; M4.1). Freelancer checks keep fixed untuned defaults."),
        "splits": {"fit": "train/tune (80%)", "check": "train/val (20%)",
                   "test": "never used to fit T_* thresholds or no_escalation"},
        "default": FREELANCER,
        "per_check": per,
    }
    TH_PATH.write_text(json.dumps(data, indent=2) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fit-only", action="store_true")
    args = ap.parse_args()
    RESULTS.mkdir(parents=True, exist_ok=True)
    docs, skipped = load(TRAIN_FILE)
    tune_docs, val_docs = split_train(docs)
    rows = asyncio.run(score_train(docs)) if not args.fit_only else {
        json.loads(l)["title"]: json.loads(l) for l in RAW.read_text().splitlines() if not json.loads(l).get("error")}
    errors = [r for r in rows.values() if r.get("error")]
    fitted = fit(rows, tune_docs, val_docs)
    spend = sum(r.get("cost", 0) for r in rows.values())
    report = {
        "split_file": TRAIN_FILE.name, "contracts": len(docs), "skipped_over_120k": len(skipped),
        "tune_n": len(tune_docs), "val_n": len(val_docs), "scored": len(rows), "errors": len(errors),
        "rune_errors": sorted({e for r in rows.values() for e in r.get("errors", [])}),
        "spend_usd": round(spend, 4),
        "targets": {"recall": RECALL_TARGET, "precision": PRECISION_TARGET},
        **fitted,
    }
    OUT.write_text(json.dumps(report, indent=2) + "\n")
    write_thresholds(fitted, len(tune_docs), len(val_docs))
    print(f"\n{'check':40} {'T_gate':>7} {'T_lo':>7} {'T_flag':>7} {'T_hi':>7} | val rec@lo prec@hi f1@flag")
    for cid, th in fitted["per_check"].items():
        v = fitted["val"][cid]
        f = lambda x: "  n/a " if x is None else f"{x:6.2f}"
        print(f"{cid:40} {th['T_gate']:7.4f} {th['T_lo']:7.4f} {th['T_flag']:7.4f} {th['T_hi']:7.4f} | "
              f"{f(v['recall_at_T_lo'])} {f(v['precision_at_T_hi'])} {f(v['f1_at_T_flag'])}  {'; '.join(th['notes'])}")
    print(f"spend ${spend:.4f}; wrote {OUT.relative_to(config.ROOT)} and app/thresholds.json")


if __name__ == "__main__":
    main()
