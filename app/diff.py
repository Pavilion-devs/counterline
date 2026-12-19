"""M5b: v1 -> v2 diff.

Three pure pieces, no model calls:
  text_diff(v1, v2)        clause-level diff of the two section lists (difflib). Section IDs
                           can shift, so sections are matched by content, never by ID.
  plan_system2(...)        which checks System 2 must re-verify on v2, and which v1 verdicts
                           are provably still valid and can be reused.
  check_diff(...)          fixed / newly added / unchanged per check, with Δp and the
                           measured run-to-run jitter deadband.

Deadband rule (lead, 15-m4-review-verdicts): always show bucket flips; a flip with
|Δp| under the deadband gets a "borderline (within measured run-to-run jitter)" badge.
The deadband is read from eval/results/jitter.json, never typed in.
"""
from __future__ import annotations

import json
import re
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path

from .bucket import ASK_A_LAWYER, CONFIRMED, NOT_FLAGGED
from .glm import GlmResult
from .negotiate import VERIFIED_STATUSES
from .verify import check_quote, normalize

JITTER_PATH = Path(__file__).resolve().parent.parent / "eval" / "results" / "jitter.json"
FALLBACK_DEADBAND = 0.10        # the rule's floor, used only if jitter.json is missing
BORDERLINE = "borderline (within measured run-to-run jitter)"
UNTOUCHED = "the edit didn't touch this clause: the change comes from the models, not the text"

FIXED, NEW, UNCHANGED = "fixed", "newly_added", "unchanged"


@lru_cache(maxsize=1)
def deadband() -> dict:
    """{"value", "rule", "source"} from the M4 jitter run."""
    try:
        j = json.loads(JITTER_PATH.read_text())
        return {"value": float(j["deadband"]), "rule": j.get("deadband_rule"),
                "p95_abs_dp": j.get("p95_abs_dp"), "source": "eval/results/jitter.json"}
    except (OSError, ValueError, KeyError, TypeError):
        return {"value": FALLBACK_DEADBAND, "rule": "max(0.10, 2 x pairwise p95 |dp|)",
                "p95_abs_dp": None, "source": "fallback floor (jitter.json missing)"}


# ---------------------------------------------------------------- clause-level text diff

def _words(s: str) -> list[str]:
    return re.findall(r"\S+|\s+", s)


def word_ops(a: str, b: str) -> list[dict]:
    """Word-level ops inside one changed clause: [{"op": equal|delete|insert, "text"}]."""
    wa, wb = _words(a), _words(b)
    out: list[dict] = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, wa, wb, autojunk=False).get_opcodes():
        if tag == "equal":
            out.append({"op": "equal", "text": "".join(wa[i1:i2])})
            continue
        if i2 > i1:
            out.append({"op": "delete", "text": "".join(wa[i1:i2])})
        if j2 > j1:
            out.append({"op": "insert", "text": "".join(wb[j1:j2])})
    return out


def text_diff(v1: dict, v2: dict) -> dict:
    """Clause-level diff. Sections are compared by normalised content, so a section that
    only moved (its ID shifted because something was inserted above it) is "equal".
    A replaced block of N v1 clauses by M v2 clauses is paired clause by clause, with
    word-level ops for each pair."""
    s1, s2 = v1["sections"], v2["sections"]
    n1, n2 = [normalize(s[3]) for s in s1], [normalize(s[3]) for s in s2]
    changes: list[dict] = []
    stats = {"equal": 0, "changed": 0, "added": 0, "removed": 0, "moved_ids": 0}
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, n1, n2, autojunk=False).get_opcodes():
        if tag == "equal":
            stats["equal"] += i2 - i1
            stats["moved_ids"] += sum(1 for k in range(i2 - i1) if s1[i1 + k][0] != s2[j1 + k][0])
            continue
        a, b = list(range(i1, i2)), list(range(j1, j2))
        for k in range(max(len(a), len(b))):
            ia = a[k] if k < len(a) else None
            jb = b[k] if k < len(b) else None
            if ia is not None and jb is not None:
                stats["changed"] += 1
                changes.append({"op": "changed", "v1_section": s1[ia][0], "v2_section": s2[jb][0],
                                "v1_text": s1[ia][3], "v2_text": s2[jb][3],
                                "words": word_ops(s1[ia][3], s2[jb][3])})
            elif ia is not None:
                stats["removed"] += 1
                changes.append({"op": "removed", "v1_section": s1[ia][0], "v2_section": None,
                                "v1_text": s1[ia][3], "v2_text": None})
            else:
                stats["added"] += 1
                changes.append({"op": "added", "v1_section": None, "v2_section": s2[jb][0],
                                "v1_text": None, "v2_text": s2[jb][3]})
    return {"changes": changes, "stats": stats, "identical": not changes}


# ---------------------------------------------------------------- which checks System 2 re-runs

def band(p: float | None, th) -> str:
    if p is None:
        return "none"
    if p < th.t_lo:
        return "below"
    return "high" if p >= th.t_hi else "mid"


def plan_system2(checks, probs_v2: dict, v1_rows: dict, v2_sections: list, thresholds_for,
                 db: float, td: dict | None = None) -> tuple[list, dict[str, GlmResult], dict[str, str], dict]:
    """Decide, per check with p_v2 >= T_lo, whether v1's System 2 verdict is still valid.

    A v1 verdict is reused only when it's provably unchanged:
      - the Pass-1 band (below / mid / high) is the same in v1 and v2 (from v1's stored
        band, computed on the UNROUNDED p — a rounded 0.881 can sit in another band than
        the 0.88096 it came from), AND
      - the edit didn't touch the clause holding v1's evidence (quote's section, or
        Rune's hint when v1 said absent — appending a carve-out right next to a still-
        verbatim quote must re-verify, review M5b #2), AND
      - v1 found the clause and its verbatim quote is still in v2 (located afresh,
        since section IDs can shift), OR v1 said "absent" and |Δp| < deadband.
    Everything else (band changed, clause edited, quote edited away, v1 failed, v1
    not run) is re-verified. Returns (checks_to_verify, reused_glm_results,
    why_per_check, quote_checks_for_reused) — the pipeline reuses those QuoteChecks
    instead of scanning v2 a second time (review M5b #6).

    Section IDs are per version: v1's evidence (true_section, hint) is checked against
    the v1 sections the edit changed (ch1), and the quote re-located in v2 against the
    v2 sections the edit changed (ch2). A single merged set would re-run a clause that
    only shifted (an insert before it renumbers it) and would reuse a duplicate quote
    that now binds to an edited v2 section (review M5c #4)."""
    changes = (td or {}).get("changes", [])
    ch1 = {ch["v1_section"] for ch in changes if ch.get("v1_section")}
    ch2 = {ch["v2_section"] for ch in changes if ch.get("v2_section")}
    rerun, reused, why, qcs = [], {}, {}, {}
    for c in checks:
        p2 = probs_v2.get(c.id)
        th = thresholds_for(c.id)
        if p2 is None or p2 < th.t_lo:
            continue                                     # no System 2 on v2 at all
        r1 = v1_rows.get(c.id) or {}
        p1 = r1.get("p")
        b1 = r1.get("band") or (band(p1, th) if p1 is not None else None)
        if p1 is not None and b1 != band(p2, th):
            rerun.append(c); why[c.id] = f"band_changed:{b1}->{band(p2, th)}"
            continue
        if r1.get("present") is None or p1 is None:      # v1 not verified, or failed
            rerun.append(c); why[c.id] = "not_verified_in_v1"
            continue
        hint1 = (r1.get("hint") or [None])[0]
        if r1["present"]:
            if r1.get("true_section") in ch1 or hint1 in ch1:
                rerun.append(c); why[c.id] = "clause_edited"      # the quote may still
                continue                                          # match, the clause changed
            q = r1.get("quote")
            qc = check_quote(q, None, v2_sections) if q else None
            if qc is not None and qc.true_section in ch2:
                rerun.append(c); why[c.id] = "clause_edited"      # the quote now binds to an
                continue                                          # edited v2 section
            if qc is not None and qc.status in ("verified", "corrected") and qc.true_section:
                reused[c.id] = GlmResult(present=True, section=qc.true_section, quote=q,
                                         explanation=r1.get("explanation"))
                qcs[c.id] = qc
                why[c.id] = "reused:quote_unchanged"
            else:
                rerun.append(c); why[c.id] = "quote_edited"
        elif hint1 in ch1:
            rerun.append(c); why[c.id] = "clause_edited"          # the hinted section
            continue                                              # changed; re-check it
        elif abs(p2 - p1) < db:
            reused[c.id] = GlmResult(present=False)
            why[c.id] = "reused:absent_and_stable"
        else:
            rerun.append(c); why[c.id] = "absent_but_p_moved"
    return rerun, reused, why, qcs


# ---------------------------------------------------------------- fixed / newly added / unchanged

def concern(row: dict | None) -> bool:
    """Does this row raise a concern? Risk checks: flagged (CONFIRMED or ASK_A_LAWYER).
    Protective checks (CONFIRMED = protection found): anything but CONFIRMED.
    Info checks (governing law, assignment) are never a concern; their flips still show."""
    if not row or row.get("polarity") == "info":
        return False
    if row.get("polarity") == "protective":
        return row.get("bucket") != CONFIRMED
    return row.get("bucket") in (CONFIRMED, ASK_A_LAWYER)


def _evidence_sections(row: dict) -> set:
    """Where this row's evidence is: the verified quote's section AND Rune's top hint
    (M8: one section per version wasn't enough — the verified quote can sit in one
    section while Rune's hint points at the clause the edit actually touched)."""
    out = set()
    if row.get("quote_status") in VERIFIED_STATUSES and row.get("true_section"):
        out.add(row["true_section"])
    hint = (row.get("hint") or [None])[0]
    if hint:
        out.add(hint)
    return out


def _verified_quote_backs(row: dict) -> bool:
    """A verbatim quote was located for this row (approx matches don't count)."""
    return bool(row.get("quote_status") in VERIFIED_STATUSES and row.get("true_section"))


def check_diff(checks, v1_rows: dict, v2_rows: dict, db: float, td: dict | None = None) -> list[dict]:
    """`td` (text_diff output), when given, adds `edit_touched_clause` per check (M8):
      True   any of the check's evidence (the verified quote's section or Rune's top
             hint, in either version) is a section the edit changed;
      False  a verified quote backs the row and none of its evidence was edited (a
             flip then comes from model variation), or the two texts are identical;
      None   unknown: no verified quote, only hints that sit in unchanged text.
    Unknown never wears the "not from the edit" badge and is never dropped from the
    fixed count."""
    ch1 = {c["v1_section"] for c in (td or {}).get("changes", []) if c["v1_section"]}
    ch2 = {c["v2_section"] for c in (td or {}).get("changes", []) if c["v2_section"]}
    identical = bool(td and td.get("identical"))
    out = []
    for c in checks:
        r1, r2 = v1_rows.get(c.id) or {}, v2_rows.get(c.id) or {}
        p1, p2 = r1.get("p"), r2.get("p")
        dp = None if p1 is None or p2 is None else round(p2 - p1, 4)
        c1, c2 = concern(r1), concern(r2)
        status = FIXED if c1 and not c2 else NEW if c2 and not c1 else UNCHANGED
        flip = r1.get("bucket") != r2.get("bucket")
        borderline = bool(flip and dp is not None and abs(dp) < db)
        touched = None
        if identical:
            touched = False       # zero edits: any flip comes from the models, not the text
        elif td is not None:
            ev1, ev2 = _evidence_sections(r1), _evidence_sections(r2)
            if ev1 & ch1 or ev2 & ch2:
                touched = True
            elif _verified_quote_backs(r1) or _verified_quote_backs(r2):
                touched = False
        out.append({
            "id": c.id, "name": c.name, "polarity": c.polarity, "severity": c.severity,
            "status": status, "bucket_v1": r1.get("bucket"), "bucket_v2": r2.get("bucket"),
            "reason_v1": r1.get("reason"), "reason_v2": r2.get("reason"),
            "bucket_flip": flip, "p_v1": p1, "p_v2": p2, "dp": dp,
            "borderline": borderline,
            "badge": BORDERLINE if borderline else (UNTOUCHED if flip and touched is False else None),
            "edit_touched_clause": touched,
            "section_v1": r1.get("true_section"), "section_v2": r2.get("true_section"),
        })
    order = {FIXED: 0, NEW: 1, UNCHANGED: 2}
    out.sort(key=lambda d: (order[d["status"]], not d["bucket_flip"], -abs(d["dp"] or 0)))
    return out


def summary(diff_rows: list[dict]) -> dict:
    return {k: sum(1 for d in diff_rows if d["status"] == k) for k in (FIXED, NEW, UNCHANGED)} | {
        "bucket_flips": sum(1 for d in diff_rows if d["bucket_flip"]),
        "borderline": sum(1 for d in diff_rows if d["borderline"]),
        # flips whose evidence sits only in text the edit didn't change: model variation,
        # not the edit (counted separately so M7's headline can exclude them, review #7)
        "untouched_flips": sum(1 for d in diff_rows if d["bucket_flip"] and d["edit_touched_clause"] is False),
    }


__all__ = ["deadband", "text_diff", "word_ops", "plan_system2", "check_diff", "summary", "concern",
           "band", "FIXED", "NEW", "UNCHANGED", "BORDERLINE", "UNTOUCHED", "NOT_FLAGGED"]
