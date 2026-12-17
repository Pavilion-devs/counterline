"""CUAD loading + metrics shared by eval/tune.py and eval/run.py.

CUAD (Hendrycks et al., 2021; TheAtticusProject/cuad, CC BY 4.0): lawyer-supervised
labels. Train = data/raw/train_separate_questions.json (408 contracts),
test = data/raw/test.json (102 contracts). Tuning touches TRAIN ONLY.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path

from app.checks import cuad_checks
from app.ingest import sectionize

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "raw"
TRAIN_FILE = RAW / "train_separate_questions.json"
TEST_FILE = RAW / "test.json"
MAX_CHARS = 120_000   # our cost / section-density cap (not Rune's 256K-token limit)
RESULTS = ROOT / "eval" / "results"


def load(path: Path, max_chars: int | None = MAX_CHARS) -> tuple[list[dict], list[dict]]:
    """Returns (docs, skipped). Each doc: title, text, sections, gold{check_id: {...}}."""
    by_cuad = {c.cuad_name: c for c in cuad_checks()}
    docs, skipped = [], []
    for x in json.loads(path.read_text())["data"]:
        p = x["paragraphs"][0]
        ctx = p["context"]
        if max_chars is not None and len(ctx) > max_chars:
            skipped.append({"title": x["title"], "chars": len(ctx)})
            continue
        secs = sectionize(ctx)
        gold = {}
        for qa in p["qas"]:
            m = re.search(r'related to "(.*?)"', qa["question"])
            if not m or m.group(1) not in by_cuad:
                continue
            answers = qa["answers"]
            where = sorted({sid for a in answers for sid, s, e, _ in secs if s <= a["answer_start"] < e})
            gold[by_cuad[m.group(1)].id] = {
                "present": bool(answers),
                "sections": where,
                "answers": [a["text"] for a in answers],
            }
        docs.append({"title": x["title"], "text": ctx, "sections": secs, "gold": gold})
    return docs, skipped


def split_train(docs: list[dict], val_frac: float = 0.2) -> tuple[list[dict], list[dict]]:
    """Deterministic 80/20 tune/val split by a hash of the title (no RNG state)."""
    tune, val = [], []
    for d in docs:
        h = int(hashlib.sha256(d["title"].encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
        (val if h < val_frac else tune).append(d)
    return tune, val


# ------------------------------------------------------------------ metrics

def prf(pred: list[bool], gold: list[bool]) -> dict:
    tp = sum(p and g for p, g in zip(pred, gold))
    fp = sum(p and not g for p, g in zip(pred, gold))
    fn = sum((not p) and g for p, g in zip(pred, gold))
    prec = tp / (tp + fp) if tp + fp else None
    rec = tp / (tp + fn) if tp + fn else None
    # undefined (None) when there is nothing to find and nothing predicted; 0 if anything was wrong
    f1 = None if tp + fp + fn == 0 else 2 * tp / (2 * tp + fp + fn)
    return {"tp": tp, "fp": fp, "fn": fn, "precision": prec, "recall": rec, "f1": f1}


def aupr(scores: list[float], gold: list[bool]) -> float | None:
    """Average precision (step-wise), as in the smoke tests."""
    npos = sum(gold)
    if not npos:
        return None
    pairs = sorted(zip(scores, gold), key=lambda x: -x[0])
    hits, s = 0, 0.0
    for k, (_, y) in enumerate(pairs, 1):
        if y:
            hits += 1
            s += hits / k
    return s / npos


def precision_at_recall(scores: list[float], gold: list[bool], target: float = 0.8) -> float | None:
    """Document-level precision at the first threshold reaching >= target recall.
    Adapted from CUAD's span-level P@80%R (the official metric is span-level)."""
    npos = sum(gold)
    if not npos:
        return None
    pairs = sorted(zip(scores, gold), key=lambda x: -x[0])
    tp = 0
    for k, (_, y) in enumerate(pairs, 1):
        tp += y
        if tp / npos >= target:
            return tp / k
    return None


def jaccard(pred: str, truth: str) -> float:
    """CUAD evaluate.py get_jaccard: strip . , ; :, lower, '/'->' ', word-set Jaccard."""
    for t in (".", ",", ";", ":"):
        truth, pred = truth.replace(t, ""), pred.replace(t, "")
    truth, pred = truth.lower().replace("/", " "), pred.lower().replace("/", " ")
    a, b = set(truth.split(" ")), set(pred.split(" "))
    return len(a & b) / len(a | b) if a | b else 0.0


def span_match(pred: str | None, answers: list[str]) -> bool:
    """CUAD's span criterion: Jaccard >= 0.5 with any gold answer, or the gold answer inside the prediction."""
    if not pred:
        return False
    return any(jaccard(pred, a) >= 0.5 or a in pred for a in answers)


def calibration(scores: list[float], gold: list[bool], bins: int = 10) -> dict:
    """10-bin quantile ECE, 10-bin fixed-width ECE, Brier, and reliability-diagram data."""
    n = len(scores)
    ys = [1.0 if g else 0.0 for g in gold]
    brier = sum((s - y) ** 2 for s, y in zip(scores, ys)) / n

    def _ece(groups):
        e, diag = 0.0, []
        for idx in groups:
            if not idx:
                continue
            conf = sum(scores[i] for i in idx) / len(idx)
            acc = sum(ys[i] for i in idx) / len(idx)
            e += len(idx) / n * abs(conf - acc)
            diag.append({"n": len(idx), "mean_p": round(conf, 4), "frac_pos": round(acc, 4)})
        return e, diag

    fixed = [[i for i in range(n) if min(int(scores[i] * bins), bins - 1) == b] for b in range(bins)]
    order = sorted(range(n), key=lambda i: scores[i])
    quant = [order[b * n // bins:(b + 1) * n // bins] for b in range(bins)]
    e_fixed, d_fixed = _ece(fixed)
    e_quant, d_quant = _ece(quant)
    return {"n": n, "brier": round(brier, 4), "ece_fixed10": round(e_fixed, 4),
            "ece_quantile10": round(e_quant, 4), "reliability_fixed": d_fixed, "reliability_quantile": d_quant}


def fit_platt(scores: list[float], gold: list[bool], iters: int = 3000, lr: float = 0.05) -> tuple[float, float]:
    """Platt scaling on logit(p): q = sigmoid(a * logit(p) + b). Plain gradient descent, no deps."""
    xs = [_logit(s) for s in scores]
    ys = [1.0 if g else 0.0 for g in gold]
    a, b = 1.0, 0.0
    n = len(xs)
    for _ in range(iters):
        ga = gb = 0.0
        for x, y in zip(xs, ys):
            q = _sigmoid(a * x + b)
            ga += (q - y) * x
            gb += (q - y)
        a -= lr * ga / n
        b -= lr * gb / n
    return a, b


def apply_platt(p: float, a: float, b: float) -> float:
    return _sigmoid(a * _logit(p) + b)


def _logit(p: float) -> float:
    p = min(max(p, 1e-6), 1 - 1e-6)
    return math.log(p / (1 - p))


def _sigmoid(x: float) -> float:
    if x >= 0:
        return 1 / (1 + math.exp(-x))
    z = math.exp(x)
    return z / (1 + z)


def pctl(xs: list[float], q: float) -> float | None:
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    k = (len(xs) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)
