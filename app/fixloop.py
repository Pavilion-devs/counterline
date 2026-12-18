"""M5c: verified fix loop — what does a wording do to Rune's board?

Given a document and a target check, the candidate contract is built in CODE (no
LLM): the exact verified quote is replaced by the wording ("amend"), or — when
there is no exact quote to replace (missing protection, fuzzy quote, offsets
unknown) — the wording is appended as a new paragraph ("add"). Rune Pass 1 then
scores the candidate AND the original, concurrently, each with a fresh session id
so the comparison is like for like.

The verdict for the target check is polarity-aware (a risk check should go down,
a protective check up) and uses the shipped thresholds and the measured deadband
from eval/results/jitter.json. Every other check that moves to a worse band by at
least the deadband is reported as a side effect ("This wording may add risk: …" /
"may weaken protection: …"). Side effects can include Rune's run-to-run jitter on
other checks, since each variant is scored once.

Honesty rules:
  - the label is ALWAYS "Rune's preview score with this wording. Not legal advice,
    and not re-checked by GLM."; never "fixed", "safe" or "verified";
  - the raw scores are shown next to the label;
  - the preview does not change the board's buckets for the real contract.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
from pathlib import Path

from . import checks as checks_mod, config, diff as diffmod, rune, thresholds as th
from .fw import FwClient, FwUsage
from .negotiate import VERIFIED_STATUSES, source_text

MAX_WORDING = 4000
DISCLAIMER = "Rune's preview score with this wording. Not legal advice, and not re-checked by GLM."
LIVE_ONLY_MESSAGE = "Live mode, local with your key: this preview isn't in the recorded replay."
RECORDED_BADGE = "RECORDED REPLAY"

IMPROVED, BORDERLINE, NO_CHANGE, WORSE = "improved", "borderline", "no_change", "worse"
_RANK = {"below": 0, "mid": 1, "high": 2}
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

PREVIEWS_PATH = Path(__file__).resolve().parent.parent / "samples" / "replays" / "previews.json"


class PreviewUnavailable(Exception):
    """Rune gave no score for the target check (or the call failed); the API turns
    this into a clean 502, never a 500."""


# ---------------------------------------------------------------- input

def clean_wording(raw) -> str:
    """Plain text, control characters stripped, max 4,000 characters. Raises
    ValueError with a user-facing message when empty or too long."""
    if not isinstance(raw, str):
        raise ValueError("wording must be plain text")
    w = _CTRL.sub("", raw).replace("\r\n", "\n").replace("\r", "\n").strip()
    if not w:
        raise ValueError("wording is empty")
    if len(w) > MAX_WORDING:
        raise ValueError(f"wording is too long (max {MAX_WORDING:,} characters)")
    return w


def wording_hash(wording: str) -> str:
    return hashlib.sha256(wording.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- candidate contract (code only)

def build_candidate(doc: dict, row: dict, wording: str) -> dict:
    """The contract with the wording in place. Returns {mode, section_id, sections, text}.

    amend: ONLY when negotiate.source_text() gives an exact verified quote (not approx)
    whose [start, end) offsets in its section are known — replace exactly that span.
    add:   otherwise — append the wording as a new paragraph at the end of the hinted
           section, or at the end of the contract when there is no hint."""
    mode, sid, _ = source_text(row, doc)
    sections = [list(s) for s in doc["sections"]]
    st, en = row.get("quote_start"), row.get("quote_end")
    sec = next((s for s in sections if s[0] == sid), None) if mode == "amend" else None
    if sec is not None and isinstance(st, int) and isinstance(en, int) and 0 <= st < en <= len(sec[3]):
        sec[3] = sec[3][:st] + wording + sec[3][en:]
        out_mode, out_sid = "amend", sid
    else:
        # where to add: the exact verified quote's section when there is one (its offsets
        # are just unknown), else Rune's top hint (review M5c #5)
        exact = (row.get("quote_status") in VERIFIED_STATUSES and not row.get("quote_approx")
                 and row.get("true_section"))
        hint = row.get("true_section") if exact else (row.get("hint") or [None])[0]
        target = next((s for s in sections if s[0] == hint), None) if hint else None
        if target is None and exact:
            h = (row.get("hint") or [None])[0]
            target = next((s for s in sections if s[0] == h), None) if h else None
        if target is None:
            target = sections[-1] if sections else None
        if target is None:
            sections = [["S001", 0, len(wording), wording]]
            out_sid = "S001"
        else:
            target[3] = target[3].rstrip() + "\n\n" + wording
            out_sid = target[0]
        out_mode = "add"
    secs = [tuple(s) for s in sections]
    return {"mode": out_mode, "section_id": out_sid, "sections": secs,
            "text": "\n\n".join(s[3] for s in secs)}


# ---------------------------------------------------------------- verdict (pure)

def label_for(verdict: str, polarity: str, band_before: str, band_after: str,
              p_before: float, p_after: float, deadband: float) -> str:
    """Say what actually happened (lead ruling on review M5c #2). The 4 verdicts stay
    strict (a band move is needed to improve); the label also uses where the score
    ended up and how far it moved inside a band. Numbers come from the row."""
    protective = polarity == "protective"
    dp = p_after - p_before
    moved_txt = f"{p_before:.2f} → {p_after:.2f}"
    if verdict == BORDERLINE:
        return "Band changed, but within Rune's run-to-run noise"
    if verdict == WORSE:
        return "Rune scores this wording as weaker protection" if protective else "Rune scores this wording as riskier"
    if verdict == IMPROVED:
        if protective:
            return "Rune now sees this protection" if band_after == "high" else \
                "Rune partly sees this protection (review band)"
        return "Rune no longer flags this with your wording" if band_after == "below" else \
            "Lower risk: moved from flagged to the review band"
    # no_change: same band before and after
    if band_after == "high":
        return "Rune already sees this protection" if protective else \
            "Rune still flags this. Consider stronger wording or a lawyer"
    if band_after == "below":
        return ("Rune still doesn't see this protection. Consider stronger wording or a lawyer" if protective
                else "Rune didn't flag this before or after")
    # mid -> mid: the review band is wide, so a big move inside it is reported
    if dp <= -deadband + 1e-9:
        return (f"Score fell ({moved_txt}) and is still in the review band" if protective
                else f"Score fell ({moved_txt}) but is still in the review band")
    if dp >= deadband - 1e-9:
        return (f"Score rose ({moved_txt}) but is still in the review band" if protective
                else f"Score rose ({moved_txt}) and is still in the review band")
    return "Still in the review band"


def judge(polarity: str, p_before: float, p_after: float, t, db: float) -> dict:
    """Verdict from two fresh Rune scores. Risk: lower band is better; protective:
    higher band is better. A band move with |Δp| < deadband is borderline (either
    direction); at or above it, right way = improved, wrong way = worse. Same band =
    no_change. `direction` says which way the band moved ("better" / "worse"), so a
    borderline step can still be shown honestly; None when the band didn't move."""
    b0, b1 = diffmod.band(p_before, t), diffmod.band(p_after, t)
    moved = _RANK[b1] - _RANK[b0]
    direction = moved if polarity == "protective" else -moved
    abs_dp = abs(p_after - p_before)
    if moved == 0:
        verdict = NO_CHANGE
    elif abs_dp + 1e-9 >= db:
        verdict = IMPROVED if direction > 0 else WORSE
    else:
        verdict = BORDERLINE
    return {"verdict": verdict,
            "label": label_for(verdict, polarity, b0, b1, p_before, p_after, db),
            "direction": None if moved == 0 else ("better" if direction > 0 else "worse"),
            "band_before": b0, "band_after": b1, "dp": round(p_after - p_before, 4)}


def thresholds_for_check(check_id: str) -> dict | None:
    """The band edges for the target check from app/thresholds.json, as
    {"t_lo", "t_hi"}: below t_lo is the below-threshold band, at or above t_hi is the
    high band, between the two is the review band. None when the file has no entry for
    the check (no per-check entry and no default). M5d.2."""
    data = th.load()
    d = (data.get("per_check") or {}).get(check_id) or data.get("default")
    if not isinstance(d, dict) or "T_lo" not in d or "T_hi" not in d:
        return None
    return {"t_lo": d["T_lo"], "t_hi": d["T_hi"]}


def side_effects(checks, target_id: str, before: dict, after: dict, thresholds_for, db: float) -> list[dict]:
    """Every OTHER check that moves to a worse band by at least the deadband with this
    wording: risk checks to a higher band, protective checks to a lower band. Info
    checks have no better or worse direction and are not reported."""
    out = []
    for c in checks:
        if c.id == target_id or c.polarity == "info":
            continue
        p0, p1 = before.get(c.id), after.get(c.id)
        if p0 is None or p1 is None:
            continue
        t = thresholds_for(c.id)
        b0, b1 = diffmod.band(p0, t), diffmod.band(p1, t)
        moved = _RANK[b1] - _RANK[b0]
        worse = moved > 0 if c.polarity == "risk" else moved < 0
        if worse and abs(p1 - p0) + 1e-9 >= db:
            out.append({"id": c.id, "name": c.name, "polarity": c.polarity,
                        "p_before": round(p0, 4), "p_after": round(p1, 4),
                        "band_before": b0, "band_after": b1, "dp": round(p1 - p0, 4)})
    return out


def side_effect_text(se: list[dict]) -> str | None:
    """Split by polarity (review M5c #3): a risk check going up "may add risk", a
    protective check going down "may weaken protection"."""
    risks = [x["name"] for x in se if x.get("polarity") == "risk"]
    prots = [x["name"] for x in se if x.get("polarity") == "protective"]
    parts = ([f"may add risk: {', '.join(risks)}"] if risks else []) + \
            ([f"may weaken protection: {', '.join(prots)}"] if prots else [])
    return ("This wording " + "; ".join(parts)) if parts else None


# ---------------------------------------------------------------- the loop

_CACHE: dict[tuple, dict] = {}
MAX_CACHE = 256


def clear_cache() -> None:
    _CACHE.clear()


async def preview(fw: FwClient, doc: dict, check, row: dict, wording: str, db: float | None = None,
                  checks=None, thresholds_for=None, use_cache: bool = True) -> dict:
    """Run Rune Pass 1 on the candidate and the original concurrently (fresh session
    ids) and return the preview result. Cached by (doc_id, check_id, sha256(wording))."""
    checks = list(checks or checks_mod.all_checks())
    thresholds_for = thresholds_for or th.thresholds_for
    db_info = diffmod.deadband()
    db = db_info["value"] if db is None else db
    key = (doc["doc_id"], check.id, wording_hash(wording))
    if use_cache and key in _CACHE:
        return {**_CACHE[key], "cached": True}

    cand = build_candidate(doc, row, wording)
    orig_text = doc.get("text") or "\n\n".join(s[3] for s in doc["sections"])
    orig_doc = {"sections": doc["sections"], "text": orig_text, "session_id": str(uuid.uuid4())}
    cand_doc = {"sections": cand["sections"], "text": cand["text"], "session_id": str(uuid.uuid4())}
    t0 = time.monotonic()
    try:
        (pb, ub), (pa, ua) = await asyncio.gather(
            rune.detect(fw, checks, orig_doc, orig_doc["session_id"]),
            rune.detect(fw, checks, cand_doc, cand_doc["session_id"]))
    except Exception as e:  # noqa: BLE001 - sanitized; the API returns a clean 502
        raise PreviewUnavailable(f"Rune preview failed: {type(e).__name__}: {str(e)[:200]}") from None
    wall = time.monotonic() - t0
    p_before, p_after = pb.get(check.id), pa.get(check.id)
    if p_before is None or p_after is None:
        raise PreviewUnavailable("Rune did not return a score for this check — try again.")

    t = thresholds_for(check.id)
    v = judge(check.polarity, p_before, p_after, t, db)
    se = side_effects(checks, check.id, pb, pa, thresholds_for, db)
    result = {
        "check_id": check.id, "check_name": check.name, "polarity": check.polarity,
        "verdict": v["verdict"], "label": v["label"], "direction": v["direction"],
        "p_before": round(p_before, 4), "p_after": round(p_after, 4), "dp": v["dp"],
        "band_before": v["band_before"], "band_after": v["band_after"],
        "thresholds": thresholds_for_check(check.id),  # the band edges used (M5d.2)
        "board_p": row.get("p"),                       # the stored board score, for information
        "deadband": db, "deadband_source": db_info["source"],
        "side_effects": se,
        "side_effect_text": side_effect_text(se),
        "mode": cand["mode"], "section_id": cand["section_id"],
        "server_time_s": round(ub.server_s + ua.server_s, 3),
        "wall_time_s": round(wall, 3),
        "cost_usd": round(ub.cost(config.RUNE_MODEL) + ua.cost(config.RUNE_MODEL), 6),
        "checks_scored": len(checks),
        "missing": [c.id for c in checks if pb.get(c.id) is None or pa.get(c.id) is None],
        "disclaimer": DISCLAIMER,
        "cached": False,
    }
    if use_cache:
        if len(_CACHE) >= MAX_CACHE:
            _CACHE.clear()
        _CACHE[key] = {k: val for k, val in result.items() if k != "cached"}
    return result


# ---------------------------------------------------------------- recorded previews (REPLAY_ONLY, M7 records them)

def recorded_preview(key: str) -> dict | None:
    """A recorded preview for `key` ("<sample or doc id>/<check id>"), badged
    RECORDED REPLAY, or None. Never raises."""
    try:
        data = json.loads(PREVIEWS_PATH.read_text())
    except (OSError, ValueError):
        return None
    rec = data.get(key) if isinstance(data, dict) else None
    if not isinstance(rec, dict):
        return None
    return {**rec, "recorded_replay": True, "badge": RECORDED_BADGE}
