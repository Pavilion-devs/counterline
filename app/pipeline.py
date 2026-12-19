"""Analysis pipeline: Pass 1 (Rune detect) -> board, then Pass 2 (Rune locate
hints) and System 2 (GLM verify + quote check + buckets) which run in parallel
after the board is out.

`analyze_stream()` yields SSE-shaped events as they become ready:
  meta -> board -> hints -> [system2_error] -> confirm -> numbers -> done   (or `error`)
`numbers` always has the same shape: {status: ok | extraction_failed | error, fields,
computed (money.compute_all, board flags kept even on failure), scope, timings, cost_usd}
(+ message on error, + changed_vs_v1 on a v2).
With `prev_doc` (M5b, a v2 upload of the same contract):
  meta -> text_diff -> board -> hints -> confirm -> diff -> numbers -> done
`analyze()` consumes the same generator and returns one result dict.

Timing semantics (E0, review #1):
  *_server_s   sum of Fireworks server-processing time (compute, not elapsed)
  total_wall_s measured elapsed time from start to done (Pass 2 and System 2
               overlap, so it is NOT the sum of per-call wall times)
"""
from __future__ import annotations

import asyncio
import time
from datetime import date

from . import config, diff as diffmod, money, numbers, rune, thresholds as th
from .bucket import bucket
from .checks import all_checks
from .diff import band
from .fw import FwClient, FwUsage
from .glm import verify_checks
from .verify import check_quote

# M8: overall limit on ONE GLM call in the product pipeline (the quote check and the
# deal-numbers extraction), retries included. The benchmark's thinking arm has a p90
# of 95 s, so the limit lives here and NOT in FwClient's default; the benchmark passes
# glm_limit_s=None and is unchanged.
GLM_LIMIT_S = 45.0


def _timeout_msg(limit: float | None) -> str:
    """Safe with any limit: the seconds when it's known, plain words when it isn't
    (a limit of None means no limit, so the message never mixes the two up)."""
    return f"timed out after {limit:g} s (retries included)" if limit is not None else "timed out"


def _check_brief(c, p: float | None, verifying: bool) -> dict:
    return {"id": c.id, "name": c.name, "group": c.group, "polarity": c.polarity,
            "severity": c.severity, "benchmarked": c.benchmarked,
            "p": None if p is None else round(p, 4), "verifying": verifying}


def _row(c, p, hints, g, qc) -> dict:
    b, reason, escalated = bucket(c, p, g, qc, th.thresholds_for(c.id))
    ok = g is not None and not g.failed and g.present
    return {
        "id": c.id, "name": c.name, "group": c.group, "polarity": c.polarity,
        "severity": c.severity, "benchmarked": c.benchmarked,
        "p": None if p is None else round(p, 4),
        # the band from the UNROUNDED p: a rounded 0.881 may sit in another band than
        # the 0.88096 it came from (plan_system2 compares against this, review #7)
        "band": None if p is None else band(p, th.thresholds_for(c.id)),
        "hint": hints.get(c.id) or [],
        "bucket": b, "reason": reason, "escalated": escalated,
        "why_it_matters": c.why_it_matters,
        "present": None if g is None or g.failed else g.present,
        "cited_section": g.section if g else None,
        "true_section": qc.true_section if qc else None,
        "quote_status": qc.status if qc else None,
        "quote_approx": bool(qc and qc.approx),      # approx: NOT the contract's own words
        "quote_start": qc.start if qc else None,
        "quote_end": qc.end if qc else None,
        "quote": g.quote if ok else None,
        "explanation": g.explanation if ok else None,
    }


async def _cancel(*tasks) -> None:
    for t in tasks:
        if t is not None and not t.done():
            t.cancel()
    for t in tasks:
        if t is not None:
            try:
                await t
            except BaseException:  # noqa: BLE001 - cancelled or failed; we're cleaning up
                pass


async def analyze_stream(fw: FwClient, doc: dict, checks=None, with_numbers: bool = True,
                         prev_doc: dict | None = None, glm_limit_s: float | None = GLM_LIMIT_S):
    """Yield {"event": name, "data": {...}} dicts. The board event is yielded as
    soon as Pass 1 returns; nothing about GLM blocks it. If the consumer stops
    early (client disconnect), pending Fireworks calls are cancelled (review #14).

    `glm_limit_s` (M8) is the overall limit on one GLM call (quote check / numbers),
    retries included: on timeout the pending request is cancelled and the existing
    failure path runs (system2_error + ASK_A_LAWYER rows, or a numbers error event).
    None means no limit (the benchmark).

    `prev_doc` (M5b): an analysed v1 of the same contract. Pass 1 always re-runs;
    System 2 re-verifies only checks whose v1 verdict can't be shown to still hold
    (diff.plan_system2); the others reuse v1's verdict, re-located in v2's text."""
    checks = list(checks or all_checks())
    session_id = doc["session_id"]
    t0 = time.monotonic()

    yield {"event": "meta", "data": {
        "doc_id": doc["doc_id"], "session_id": session_id,
        "sections": [[sid, txt] for sid, _, _, txt in doc["sections"]],
        "warnings": doc.get("warnings", []),
        "filename_kind": doc.get("filename_kind"),
        "sample": doc.get("sample"),
        "thresholds": th.provenance(),
        "prev_doc_id": prev_doc["doc_id"] if prev_doc else None,
    }}

    db = diffmod.deadband()["value"]
    td = None
    if prev_doc is not None:
        # code only, instant: the clause-level diff goes out before any model call.
        # Off the event loop (review M5b #6): difflib on a long contract isn't free.
        td = await asyncio.to_thread(diffmod.text_diff, prev_doc, doc)
        yield {"event": "text_diff", "data": td}

    # ---- Pass 1: detect (noul) — the board ----
    try:
        probs, u1 = await rune.detect(fw, checks, doc, session_id)
    except Exception as e:  # noqa: BLE001
        yield {"event": "error", "data": {"message": f"Pass 1 failed: {type(e).__name__}: {str(e)[:200]}"}}
        return
    pass1_elapsed = time.monotonic() - t0

    def p_of(c):
        return probs.get(c.id)  # None = Rune gave no answer (never treated as 0)

    gated = [c for c in checks if p_of(c) is not None and p_of(c) >= th.thresholds_for(c.id).t_gate]
    glm_checks = [c for c in checks if p_of(c) is not None and p_of(c) >= th.thresholds_for(c.id).t_lo]
    reused: dict = {}
    plan_why: dict = {}
    plan_qcs: dict = {}
    if prev_doc is not None:
        # off the event loop: this re-locates up to 18 v1 quotes in v2 (review #6)
        glm_checks, reused, plan_why, plan_qcs = await asyncio.to_thread(
            diffmod.plan_system2, checks, probs, prev_doc.get("board_rows") or {},
            doc["sections"], th.thresholds_for, db, td)
    glm_ids = {c.id for c in glm_checks}

    yield {"event": "board", "data": {
        # `verifying` = a fresh GLM call is in flight for this check; reused v1 verdicts
        # need no call (they arrive with the confirm event, review M5b #15)
        "checks": [_check_brief(c, p_of(c), c.id in glm_ids) for c in checks],
        "timings": {"pass1_server_s": round(u1.server_s, 3), "pass1_wall_s": round(u1.wall_s, 3)},
        "cost_usd": round(u1.cost(config.RUNE_MODEL), 6),
        "requests": u1.requests,
        "missing": [c.id for c in checks if p_of(c) is None],
    }}

    # ---- Pass 2 hints + System 2 in parallel (neither blocks the board) ----
    u3 = FwUsage()  # caller-owned: attempt-1 spend/errors survive an attempt-2 failure
    loc_task = asyncio.create_task(rune.locate(fw, gated, doc, session_id)) if gated else None
    sys2_task = asyncio.create_task(verify_checks(fw, glm_checks, doc, session_id, usage=u3)) if glm_checks else None
    extra_errors: list[str] = []

    try:
        hints: dict = {}
        u2 = None
        if loc_task:
            try:
                hints, u2 = await loc_task
            except Exception as e:  # noqa: BLE001 - hints are optional
                extra_errors.append(f"hints: {type(e).__name__}")
                yield {"event": "hints", "data": {"hints": {}, "error": type(e).__name__}}
            else:
                yield {"event": "hints", "data": {
                    "hints": dict(hints),
                    "timings": {"server_s": round(u2.server_s, 3), "wall_s": round(u2.wall_s, 3)},
                    "cost_usd": round(u2.cost(config.RUNE_MODEL), 6),
                }}
        else:
            yield {"event": "hints", "data": {"hints": {}}}

        glm_results: dict = dict(reused)
        if sys2_task:
            try:
                async with asyncio.timeout(glm_limit_s):
                    fresh, _ = await sys2_task
                glm_results.update(fresh)
            except TimeoutError:
                # the limit cancelled the pending request: the GLM checks take the
                # existing failure path (verification_failed rows, UI shows it)
                msg = f"system2: {_timeout_msg(glm_limit_s)}"
                extra_errors.append(msg)
                yield {"event": "system2_error", "data": {"message": msg}}
            except Exception as e:  # noqa: BLE001 - every GLM check becomes verification_failed
                msg = f"system2: {type(e).__name__}: {str(e)[:200]}"
                extra_errors.append(msg)
                yield {"event": "system2_error", "data": {"message": msg}}
    finally:
        await _cancel(loc_task, sys2_task)  # no-op when both finished

    # ---- verify quotes (off the event loop) + buckets ----
    def _verify_all() -> dict:
        out = {}
        for c in checks:
            g = glm_results.get(c.id)
            # whenever GLM says present: a missing/empty quote is a not_found, never silent (review #6)
            if g is not None and not g.failed and g.present:
                # a reused v1 verdict already carries its v2 QuoteCheck from the plan
                # step; don't scan the document a second time (review M5b #6)
                out[c.id] = plan_qcs.get(c.id) or check_quote(g.quote, g.section, doc["sections"])
        return out

    qcs = await asyncio.to_thread(_verify_all)
    rows = {c.id: _row(c, p_of(c), hints, glm_results.get(c.id), qcs.get(c.id)) for c in checks}
    if prev_doc is not None:
        for cid, r in rows.items():
            r["system2"] = ("reused_v1" if cid in reused else "rerun" if cid in plan_why else "not_needed")
            r["system2_why"] = plan_why.get(cid)
    counts: dict[str, int] = {}
    for r in rows.values():
        counts[r["bucket"]] = counts.get(r["bucket"], 0) + 1

    total_cost = (u1.cost(config.RUNE_MODEL) + (u2.cost(config.RUNE_MODEL) if u2 else 0)
                  + u3.cost(config.GLM_MODEL))
    server_total = u1.server_s + (u2.server_s if u2 else 0) + u3.server_s
    yield {"event": "confirm", "data": {
        "rows": rows, "bucket_counts": counts,
        "timings": {"system2_server_s": round(u3.server_s, 3), "system2_wall_s": round(u3.wall_s, 3)},
        "cost_usd": round(total_cost, 6),
    }}

    if prev_doc is not None:
        drows = diffmod.check_diff(checks, prev_doc.get("board_rows") or {}, rows, db, td)
        yield {"event": "diff", "data": {
            "prev_doc_id": prev_doc["doc_id"], "checks": drows, "summary": diffmod.summary(drows),
            "deadband": diffmod.deadband(),
            "system2_rerun": sorted(c.id for c in glm_checks), "system2_reused": sorted(reused),
        }}

    # ---- M5a: deal numbers -> money and what-ifs (after System 2, so GLM's prompt cache is warm) ----
    doc["board_rows"] = rows
    u4 = FwUsage()
    if with_numbers:
        try:
            async with asyncio.timeout(glm_limit_s):
                nums = await numbers.extract(fw, doc, session_id, rows=rows, usage=u4)
        except TimeoutError:
            # same event shape as any numbers error: board-derived lines still computed
            nums = {"status": "error", "message": _timeout_msg(glm_limit_s),
                    "fields": {}, "scope": numbers.SCOPE,
                    "computed": money.compute_all(numbers.to_inputs({}, rows), date.today())}
            extra_errors.append("numbers: timeout")
        except Exception as e:  # noqa: BLE001 - numbers are optional; the board and buckets stand
            # same event shape as success: board-derived lines still computed (review #10)
            nums = {"status": "error", "message": f"{type(e).__name__}: {str(e)[:200]}", "fields": {},
                    "scope": numbers.SCOPE,
                    "computed": money.compute_all(numbers.to_inputs({}, rows), date.today())}
            extra_errors.append(f"numbers: {type(e).__name__}")
        doc["numbers_fields"] = nums.get("fields", {})
        doc["numbers_status"] = nums.get("status")
        if prev_doc is not None and prev_doc.get("numbers_fields") is not None:
            # only diff verified numbers when BOTH extractions succeeded (review #3):
            # a transient v2 extraction failure must not look like the client deleted
            # the fee and the start date. Each entry also carries whether the edit
            # touched the clause holding that number (review #14).
            v1_ok = prev_doc.get("numbers_status", "ok") == "ok"
            v2_ok = doc["numbers_status"] == "ok"
            if v1_ok and v2_ok:
                nums["changed_vs_v1"] = numbers_changes(
                    prev_doc["numbers_fields"], doc["numbers_fields"], td)
            else:
                nums["changed_vs_v1"] = None
                nums["changed_vs_v1_skipped"] = ("v2_numbers_not_ok" if not v2_ok
                                                else "v1_numbers_not_ok")
        total_cost += u4.cost(config.GLM_MODEL)
        server_total += u4.server_s
        yield {"event": "numbers", "data": {**nums, "timings": {"server_s": round(u4.server_s, 3),
                                                                "wall_s": round(u4.wall_s, 3)},
                                            "cost_usd": round(u4.cost(config.GLM_MODEL), 6)}}

    yield {"event": "done", "data": {
        "timings": {
            "pass1_server_s": round(u1.server_s, 3),
            "pass1_wall_s": round(pass1_elapsed, 3),
            "total_server_s": round(server_total, 3),
            "total_wall_s": round(time.monotonic() - t0, 3),
        },
        "cost_usd": round(total_cost, 6),
        "bucket_counts": counts,
        "errors": u1.errors + (u2.errors if u2 else []) + u3.errors + u4.errors + extra_errors,
    }}


def numbers_changes(f1: dict, f2: dict, td: dict | None = None) -> dict:
    """Verified deal numbers that differ between v1 and v2 (value, period or cap kind).
    With `td` (text_diff output), each entry says whether the edit touched the clause
    holding the number: False means the difference is extraction variance on text
    nobody changed (seen live in M5b), not the client's edit (review #14)."""
    def key(f):
        f = f or {}
        return (f.get("value"), f.get("period"), f.get("kind")) if f.get("status") == "verified" else None

    ch1 = {c["v1_section"] for c in (td or {}).get("changes", []) if c["v1_section"]}
    ch2 = {c["v2_section"] for c in (td or {}).get("changes", []) if c["v2_section"]}
    identical = bool(td and td.get("identical"))
    out = {}
    for name in numbers.FIELDS:
        a, b = key(f1.get(name)), key(f2.get(name))
        if a != b:
            entry = {"v1": None if a is None else (f1.get(name) or {}).get("value"),
                     "v2": None if b is None else (f2.get(name) or {}).get("value"),
                     "v1_detail": a and [x for x in a[1:] if x], "v2_detail": b and [x for x in b[1:] if x]}
            if td is not None:
                s1 = (f1.get(name) or {}).get("true_section")
                s2 = (f2.get(name) or {}).get("true_section")
                entry["edit_touched_clause"] = False if identical else (
                    bool((s1 and s1 in ch1) or (s2 and s2 in ch2)) if (s1 or s2) else None)
            out[name] = entry
    return out


async def analyze(fw: FwClient, doc: dict, checks=None, with_numbers: bool = True,
                  prev_doc: dict | None = None, glm_limit_s: float | None = GLM_LIMIT_S) -> dict:
    """Non-streaming convenience: consume analyze_stream into one dict.
    Errors are accumulated (+=), never overwritten (review #1)."""
    result: dict = {"doc_id": doc["doc_id"], "session_id": doc["session_id"], "errors": []}
    async for ev in analyze_stream(fw, doc, checks, with_numbers=with_numbers, prev_doc=prev_doc,
                                   glm_limit_s=glm_limit_s):
        name, data = ev["event"], ev["data"]
        if name == "board":
            result["pass1"] = data
        elif name == "hints":
            result["hints"] = data.get("hints", {})
        elif name == "confirm":
            result["checks"] = data["rows"]
            result["bucket_counts"] = data["bucket_counts"]
        elif name == "numbers":
            result["numbers"] = data
        elif name == "text_diff":
            result["text_diff"] = data
        elif name == "diff":
            result["diff"] = data
        elif name == "done":
            result["timings"] = data["timings"]
            result["cost_usd"] = data["cost_usd"]
            result["errors"] += [e for e in data["errors"] if e not in result["errors"]]
        elif name in ("error", "system2_error"):
            result["errors"].append(data.get("message", name))
    return result
