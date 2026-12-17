"""Threshold loading. `app/thresholds.json` is generated — until M4 tunes on CUAD
train (eval/tune.py), these are PROVISIONAL defaults, clearly marked.

Freelancer checks keep fixed untuned defaults: T_lo 0.3, T_flag 0.5, T_hi 0.7.
T_gate = min(0.15, T_lo).
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from .bucket import Thresholds

TH_PATH = Path(__file__).resolve().parent / "thresholds.json"

FREELANCER_DEFAULTS = {"T_gate": 0.15, "T_lo": 0.3, "T_flag": 0.5, "T_hi": 0.7}


@lru_cache(maxsize=1)
def load() -> dict:
    data = json.loads(TH_PATH.read_text())
    # enforce ordering at load time
    for d in [data["default"], *data.get("per_check", {}).values()]:
        Thresholds(d["T_gate"], d["T_lo"], d["T_flag"], d["T_hi"])
    return data


def thresholds_for(check_id: str) -> Thresholds:
    data = load()
    d = data.get("per_check", {}).get(check_id, data["default"])
    t = Thresholds(d["T_gate"], d["T_lo"], d["T_flag"], d["T_hi"])
    t.no_escalation = bool(d.get("no_escalation", False))
    return t


def provenance() -> dict:
    meta = {k: v for k, v in load().items() if k not in ("default", "per_check")}
    return meta
