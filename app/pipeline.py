"""Analysis pipeline: Pass 1 (Rune detect) -> board, then Pass 2 (Rune locate
hints) and System 2 (GLM verify + quote check + buckets) which run in parallel
after the board is out.

`analyze_stream()` yields SSE-shaped events as they become ready:
  meta -> board -> hints -> confirm -> done   (or `error`)
`analyze()` consumes the same generator and returns the final result dict.
"""
from __future__ import annotations

import asyncio

from . import config, rune, thresholds as th
from .bucket import bucket
from .checks import all_checks
from .fw import FwClient
from .glm import verify_checks
from .verify import check_quote


def _check_brief(c, p: float) -> dict:
    return {"id": c.id, "name": c.name, "group": c.group, "polarity": c.polarity,
            "severity": c.severity, "benchmarked": c.benchmarked, "p": round(p, 4)}


async def analyze_stream(fw: FwClient, doc: dict, checks=None):
    """Yield {"event": name, "data": {...}} dicts. The board event is yielded as
    soon as Pass 1 returns — nothing about GLM blocks it."""
    checks = checks or all_checks()
    session_id = doc["session_id"]

    yield {"event": "meta", "data": {
        "doc_id": doc["doc_id"], "session_id": session_id,
        "sections": [[sid, txt] for sid, _, _, txt in doc["sections"]],
        "warnings": doc.get("warnings", []),
        "filename_kind": doc.get("filename_kind"),
        "sample": doc.get("sample"),
    }}

    # ---- Pass 1: detect (noul) — the board ----
    try:
        probs, u1 = await rune.detect(fw, checks, doc, session_id)
    except Exception as e:  # noqa: BLE001
        yield {"event": "error", "data": {"message": f"Pass 1 failed: {type(e).__name__}: {str(e)[:200]}"}}
        return

    gated = [c for c in checks if probs.get(c.id, 0.0) >= th.thresholds_for(c.id).t_gate]
    glm_checks = [c for c in checks if probs.get(c.id, 0.0) >= th.thresholds_for(c.id).t_lo]

    yield {"event": "board", "data": {
        "checks": [_check_brief(c, probs.get(c.id, 0.0) or 0.0) for c in checks],
        "timings": {"pass1_server_s": round(u1.server_s, 3), "pass1_wall_s": round(u1.wall_s, 3)},
        "cost_usd": round(u1.cost(config.RUNE_MODEL), 6),
        "requests": u1.requests,
        "missing": [c.id for c in checks if c.id not in probs],
    }}

    # ---- Pass 2 hints + System 2 in parallel (neither blocks the board) ----
    loc_task = asyncio.create_task(rune.locate(fw, gated, doc, session_id)) if gated else None
    sys2_task = asyncio.create_task(verify_checks(fw, glm_checks, doc, session_id)) if glm_checks else None

    hints: dict = {}
    u2 = None
    if loc_task:
        try:
            hints, u2 = await loc_task
        except Exception as e:  # noqa: BLE001 - hints are optional
            u2 = None
            yield {"event": "hints", "data": {"hints": {}, "error": type(e).__name__}}
        else:
            yield {"event": "hints", "data": {
                "hints": {cid: v for cid, v in hints.items()},
                "timings": {"server_s": round(u2.server_s, 3), "wall_s": round(u2.wall_s, 3)},
                "cost_usd": round(u2.cost(config.RUNE_MODEL), 6),
            }}
    else:
        yield {"event": "hints", "data": {"hints": {}}}

    glm_results: dict = {}
    u3 = None
    if sys2_task:
        try:
            glm_results, u3 = await sys2_task
        except Exception as e:  # noqa: BLE001 - all GLM checks become verification_failed
            u3 = None
            yield {"event": "system2_error", "data": {"message": f"{type(e).__name__}: {str(e)[:200]}"}}

    # ---- verify quotes + buckets ----
    rows: dict[str, dict] = {}
    counts: dict[str, int] = {}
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
            "present": None if g is None else (None if g.failed else g.present),
            "cited_section": g.section if g else None,
            "true_section": qc.true_section if qc else None,
            "quote_status": qc.status if qc else None,
            "quote_start": qc.start if qc else None,
            "quote_end": qc.end if qc else None,
            "quote": g.quote if (g and not g.failed and g.present) else None,
            "explanation": g.explanation if (g and not g.failed and g.present) else None,
        }

    total_cost = (
        u1.cost(config.RUNE_MODEL)
        + (u2.cost(config.RUNE_MODEL) if u2 else 0)
        + (u3.cost(config.GLM_MODEL) if u3 else 0)
    )
    yield {"event": "confirm", "data": {
        "rows": rows, "bucket_counts": counts,
        "timings": {
            "system2_server_s": round(u3.server_s, 3) if u3 else 0.0,
            "system2_wall_s": round(u3.wall_s, 3) if u3 else 0.0,
        },
        "cost_usd": round(total_cost, 6),
    }}

    yield {"event": "done", "data": {
        "timings": {
            "pass1_server_s": round(u1.server_s, 3),
            "pass1_wall_s": round(u1.wall_s, 3),
            "total_server_s": round(u1.server_s + (u2.server_s if u2 else 0) + (u3.server_s if u3 else 0), 3),
            "total_wall_s": round(u1.wall_s + (u2.wall_s if u2 else 0) + (u3.wall_s if u3 else 0), 3),
        },
        "cost_usd": round(total_cost, 6),
        "bucket_counts": counts,
        "errors": (u1.errors if u1 else []) + (u2.errors if u2 else []) + (u3.errors if u3 else []),
    }}


async def analyze(fw: FwClient, doc: dict, checks=None) -> dict:
    """Non-streaming convenience: consume analyze_stream and assemble one dict."""
    result: dict = {"doc_id": doc["doc_id"], "session_id": doc["session_id"], "errors": []}
    async for ev in analyze_stream(fw, doc, checks):
        if ev["event"] == "board":
            result["pass1"] = ev["data"]
        elif ev["event"] == "hints":
            result["hints"] = ev["data"].get("hints", {})
        elif ev["event"] == "confirm":
            result["checks"] = ev["data"]["rows"]
            result["bucket_counts"] = ev["data"]["bucket_counts"]
        elif ev["event"] == "done":
            result["timings"] = ev["data"]["timings"]
            result["timings"] = ev["data"]["timings"]
            result["cost_usd"] = ev["data"]["cost_usd"]
            result["errors"] = ev["data"]["errors"]
        elif ev["event"] in ("error", "system2_error"):
            result["errors"].append(ev["data"].get("message", ev["event"]))
    return result
