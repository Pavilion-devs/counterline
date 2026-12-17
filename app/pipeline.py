"""Analysis pipeline: Pass 1 (Rune detect) -> board, then Pass 2 (Rune locate
hints) and System 2 (GLM verify + quote check + buckets) which run in parallel
after the board is out.

M3's SSE endpoint drives this; eval and scripts call it directly.
"""
from __future__ import annotations

import asyncio

from . import config, rune, thresholds as th
from .bucket import ASK_A_LAWYER, CONFIRMED, NOT_FLAGGED, bucket
from .checks import all_checks
from .fw import FwClient
from .glm import verify_checks
from .verify import check_quote


async def analyze(fw: FwClient, doc: dict, checks=None) -> dict:
    """Full analysis of one doc. Returns the result dict (no SSE framing here).

    Structure:
      result["board"][cid] = {p, bucket?, ...} — available right after pass 1
      result["checks"][cid] = final row with buckets, quotes, explanations
    """
    checks = checks or all_checks()
    session_id = doc["session_id"]

    # ---- Pass 1: detect (noul) — the board ----
    probs, u1 = await rune.detect(fw, checks, doc, session_id)

    gated = [c for c in checks if probs.get(c.id, 0.0) >= th.thresholds_for(c.id).t_gate]
    glm_checks = [c for c in checks if probs.get(c.id, 0.0) >= th.thresholds_for(c.id).t_lo]

    # ---- Pass 2 hints + System 2 in parallel ----
    loc_task = asyncio.create_task(rune.locate(fw, gated, doc, session_id)) if gated else None
    sys2_task = asyncio.create_task(verify_checks(fw, glm_checks, doc, session_id)) if glm_checks else None

    hints, u2 = await loc_task if loc_task else ({}, None)
    glm_results, u3 = await sys2_task if sys2_task else ({}, None)

    # ---- verify quotes + buckets ----
    rows: dict[str, dict] = {}
    counts = {}
    for c in checks:
        p = float(probs.get(c.id, 0.0) or 0.0)
        t = th.thresholds_for(c.id)
        g = glm_results.get(c.id)
        qc = None
        if g is not None and not g.failed and g.present and g.quote:
            qc = check_quote(g.quote, g.section, doc["sections"])
        b, reason, escalated = bucket(c, p, g, qc, t)
        counts[b] = counts.get(b, 0) + 1
        rows[c.id] = {
            "id": c.id, "name": c.name, "group": c.group, "polarity": c.polarity,
            "severity": c.severity, "benchmarked": c.benchmarked,
            "p": round(p, 4),
            "hint": hints.get(c.id) or [],
            "bucket": b, "reason": reason, "escalated": escalated,
            "why_it_matters": c.why_it_matters,
            # system-2 details (None when GLM wasn't called)
            "present": None if g is None else (None if g.failed else g.present),
            "cited_section": g.section if g else None,
            "true_section": qc.true_section if qc else None,
            "quote_status": qc.status if qc else None,
            "quote": g.quote if (g and not g.failed and g.present) else None,
            "explanation": g.explanation if (g and not g.failed and g.present) else None,
        }

    cost = (
        (u1.cost(config.RUNE_MODEL) if u1 else 0)
        + (u2.cost(config.RUNE_MODEL) if u2 else 0)
        + (u3.cost(config.GLM_MODEL) if u3 else 0)
    )
    return {
        "doc_id": doc["doc_id"],
        "session_id": session_id,
        "checks": rows,
        "bucket_counts": counts,
        "timings": {
            "pass1_server_s": round(u1.server_s, 3), "pass1_wall_s": round(u1.wall_s, 3),
            "total_server_s": round((u1.server_s or 0) + (u2.server_s if u2 else 0) + (u3.server_s if u3 else 0), 3),
            "total_wall_s": round((u1.wall_s or 0) + (u2.wall_s if u2 else 0) + (u3.wall_s if u3 else 0), 3),
        },
        "cost_usd": round(cost, 6),
        "errors": (u1.errors if u1 else []) + (u2.errors if u2 else []) + (u3.errors if u3 else []),
        "warnings": doc.get("warnings", []),
    }
