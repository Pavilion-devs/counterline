"""M4 eval helpers: metrics, threshold fitting, and the train/test separation (#17)."""
from __future__ import annotations

import inspect

import pytest

from eval import cuad, tune


def test_17_tune_reads_train_only():
    src = inspect.getsource(tune)
    assert "TRAIN_FILE" in src and "TEST_FILE" not in src and "test.json" not in src
    assert cuad.TRAIN_FILE.name == "train_separate_questions.json"
    assert cuad.TEST_FILE.name == "test.json"


def test_split_is_deterministic_disjoint_and_80_20():
    docs = [{"title": f"contract-{i}"} for i in range(1000)]
    a1, b1 = cuad.split_train(docs)
    a2, b2 = cuad.split_train(docs)
    assert [d["title"] for d in a1] == [d["title"] for d in a2]
    assert not {d["title"] for d in a1} & {d["title"] for d in b1}
    assert 0.15 < len(b1) / 1000 < 0.25


def test_prf_and_aupr():
    m = cuad.prf([True, True, False, False], [True, False, True, False])
    assert (m["tp"], m["fp"], m["fn"]) == (1, 1, 1) and m["f1"] == pytest.approx(0.5)
    assert cuad.prf([False, False], [False, False])["f1"] is None          # nothing to find, nothing claimed
    assert cuad.prf([True, False], [False, False])["f1"] == 0.0            # a false positive is a real 0
    assert cuad.aupr([0.9, 0.8, 0.1], [True, True, False]) == pytest.approx(1.0)
    assert cuad.aupr([0.9, 0.8, 0.1], [False, True, True]) == pytest.approx((1 / 2 + 2 / 3) / 2)
    assert cuad.aupr([0.5], [False]) is None


def test_precision_at_80_recall():
    # 5 positives; ranks: P P N P P N P -> 80% recall (4/5) reached at rank 5 -> precision 4/5
    s = [0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3]
    g = [True, True, False, True, True, False, True]
    assert cuad.precision_at_recall(s, g, 0.8) == pytest.approx(4 / 5)


def test_span_match_like_cuad_evaluate():
    gold = ["This Agreement shall be governed by the laws of the State of New York."]
    assert cuad.span_match("governed by the laws of the State of New York", gold)          # jaccard >= 0.5
    assert cuad.span_match("Section 9. " + gold[0] + " Venue shall be Manhattan.", gold)    # gold inside pred
    assert not cuad.span_match("Licensee shall pay all fees within thirty days.", gold)
    assert not cuad.span_match(None, gold)


def test_calibration_perfect_and_bad():
    s = [0.0] * 50 + [1.0] * 50
    g = [False] * 50 + [True] * 50
    c = cuad.calibration(s, g)
    assert c["ece_fixed10"] == 0 and c["ece_quantile10"] == 0 and c["brier"] == 0
    bad = cuad.calibration([0.9] * 100, [False] * 100)
    assert bad["ece_fixed10"] == pytest.approx(0.9)


def test_platt_moves_overconfident_scores_toward_base_rate():
    s = [0.99] * 50 + [0.01] * 50
    g = [True] * 25 + [False] * 25 + [False] * 50
    a, b = cuad.fit_platt(s, g, iters=2000)
    assert cuad.apply_platt(0.99, a, b) < 0.9


def test_fit_check_ordering_and_targets():
    import random
    rnd = random.Random(0)
    scores, gold = [], []
    for _ in range(300):
        g = rnd.random() < 0.3
        scores.append(min(1, max(0, rnd.gauss(0.75 if g else 0.2, 0.2))))
        gold.append(g)
    th = tune.fit_check(scores, gold, "high")
    assert 0 < th["T_gate"] <= th["T_lo"] <= th["T_flag"] <= th["T_hi"] < 1
    assert th["T_gate"] == min(0.15, th["T_lo"])
    rec = cuad.prf([s >= th["T_lo"] for s in scores], gold)["recall"]
    assert rec >= 0.90
    prec = cuad.prf([s >= th["T_hi"] for s in scores], gold)["precision"]
    assert prec >= 0.90 or th["T_hi"] == tune.CEIL


def test_t_lo_capped_at_0_15_and_uncapped_value_recorded():
    # bimodal scores: the uncapped rule would pick a T_lo near 0.95
    scores = [0.99] * 85 + [0.96] * 3 + [0.3] * 12 + [0.01] * 200
    gold = [True] * 85 + [True] * 3 + [True] * 12 + [False] * 200
    th = tune.fit_check(scores, gold, "med")
    assert th["T_lo"] <= tune.T_LO_CAP
    assert th["T_lo_uncapped"] > 0.5
    assert any("capped" in n for n in th["notes"])
    assert 0 < th["T_gate"] <= th["T_lo"] <= th["T_flag"] <= th["T_hi"] < 1


def test_fit_check_easy_check_has_no_inverted_band():
    scores = [0.99] * 40 + [0.01] * 60
    gold = [True] * 40 + [False] * 60
    th = tune.fit_check(scores, gold, "low")
    assert th["T_lo"] <= th["T_flag"] <= th["T_hi"]
