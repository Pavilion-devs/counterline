"""Load the check catalogue from checks.yaml."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Optional

import yaml

CHECKS_PATH = Path(__file__).resolve().parent / "checks.yaml"


class Check:
    __slots__ = ("id", "name", "group", "polarity", "severity", "question",
                 "why_it_matters", "benchmarked", "cuad_name")

    def __init__(self, raw: dict):
        for k in self.__slots__:
            setattr(self, k, raw.get(k))
        assert self.id and self.question
        assert self.polarity in ("risk", "protective", "info"), self.id
        assert self.severity in ("high", "med", "low"), self.id
        assert self.group in ("CUAD", "Freelancer"), self.id


@lru_cache(maxsize=1)
def all_checks() -> tuple[Check, ...]:
    data = yaml.safe_load(CHECKS_PATH.read_text())
    checks = tuple(Check(c) for c in data["checks"])
    ids = [c.id for c in checks]
    assert len(ids) == len(set(ids)), "duplicate check ids"
    return checks


def by_id() -> dict[str, Check]:
    return {c.id: c for c in all_checks()}


def cuad_checks() -> tuple[Check, ...]:
    return tuple(c for c in all_checks() if c.group == "CUAD")


def get(check_id: str) -> Optional[Check]:
    return by_id().get(check_id)
