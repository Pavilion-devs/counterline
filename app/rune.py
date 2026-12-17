"""Rune (System One) engine: Pass 1 detect (noul) and Pass 2 locate (choice hint).

Facts encoded here (from the Dec 17 smoke tests):
- POST /systemone {"model", "state", "questions": {id: {...}}}
- Question text limit 16K tokens -> batch at <= 12,000 estimated tokens
  (len(json.dumps(q))/3 underestimates real packing, so 12K is the budget),
  and bisect-on-HTTP-400 ("packed branch span") recursively on the same session.
- Limits: 256 questions/request, 4 MiB state, 8 MiB body.
- x-session-affinity on every call; the state is cached per replica (exact prefix),
  questions are never cached.
"""
from __future__ import annotations

import json

from . import config
from .checks import Check
from .fw import FwClient, FwError, FwRetryable400, FwUsage
from .ingest import rune_state

Q_TOKEN_BUDGET = 12_000          # estimated tokens of question text per request
MAX_QUESTIONS_PER_REQUEST = 256
MAX_STATE_BYTES = 4 * 1024 * 1024
MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_SECTIONS = 150               # choice allows 208 options incl. "none"
NONE_OPTION = "none"


class RuneCapError(ValueError):
    """Request would exceed a documented Rune limit; never sent."""


def estimate_tokens(q: dict) -> float:
    return len(json.dumps(q)) / 3.0


def batch_questions(questions: dict, budget: float = Q_TOKEN_BUDGET) -> list[dict]:
    """Pack question dicts into requests under the question-text budget and the
    256-questions cap. Greedy, preserving order; a single oversized question is
    still emitted alone (and will then bisect/degrade on the server 400)."""
    batches: list[dict] = []
    cur: dict = {}
    size = 0.0
    for qid, q in questions.items():
        s = estimate_tokens(q)
        if cur and (size + s > budget or len(cur) >= MAX_QUESTIONS_PER_REQUEST):
            batches.append(cur)
            cur, size = {}, 0.0
        cur[qid] = q
        size += s
    if cur:
        batches.append(cur)
    return batches


def _check_caps(state: dict, questions: dict) -> None:
    state_bytes = len(json.dumps(state).encode())
    if state_bytes > MAX_STATE_BYTES:
        raise RuneCapError(f"state is {state_bytes} bytes; Rune's limit is {MAX_STATE_BYTES}")
    if len(questions) > MAX_QUESTIONS_PER_REQUEST:
        raise RuneCapError(f"{len(questions)} questions; Rune's limit is {MAX_QUESTIONS_PER_REQUEST}")
    body_bytes = len(json.dumps({"model": config.RUNE_MODEL, "state": state, "questions": questions}).encode())
    if body_bytes > MAX_BODY_BYTES:
        raise RuneCapError(f"request body is {body_bytes} bytes; Rune's limit is {MAX_BODY_BYTES}")


def _noul_questions(checks: list[Check]) -> dict:
    return {c.id: {"type": "noul", "instructions": c.question} for c in checks}


def _choice_criteria(sections: list[tuple], short: bool = True) -> dict:
    if short:
        crit = {sid: f"{sid}: {t[:25]}" for sid, _, _, t in sections[:MAX_SECTIONS]}
    else:
        crit = {sid: sid for sid, _, _, _ in sections[:MAX_SECTIONS]}
    crit[NONE_OPTION] = "none of these"
    return crit


def _choice_questions(checks: list[Check], sections: list[tuple], short: bool = True) -> dict:
    crit = _choice_criteria(sections, short=short)
    return {
        c.id: {
            "type": "choice",
            "instructions": f"Which section of the contract contains the clause about \"{c.name}\"? "
                            f"Definition: {c.question}. Pick \"{NONE_OPTION}\" if no section does.",
            "criteria": crit,
        }
        for c in checks
    }


async def _send_with_bisect(client: FwClient, state: dict, questions: dict, headers: dict,
                            usage: FwUsage, out: dict, failed: list | None = None) -> None:
    """Send one batch; on a question-size 400 split in half and retry recursively.

    A single question that still 400s is appended to `failed` (if given) and the
    rest of the batch carries on; without `failed` it raises, as before.
    """
    _check_caps(state, questions)
    try:
        body = await client.post("/systemone", {"model": config.RUNE_MODEL, "state": state, "questions": questions},
                                 headers=headers, usage=usage)
        out.update(body.get("answers") or {})
        return
    except FwRetryable400:
        if len(questions) == 1:
            if failed is None:
                raise
            failed.extend(questions.keys())
            return
        items = list(questions.items())
        mid = len(items) // 2
        for half in (dict(items[:mid]), dict(items[mid:])):
            await _send_with_bisect(client, state, half, headers, usage, out, failed)


async def detect(client: FwClient, checks: list[Check], doc: dict, session_id: str) -> tuple[dict, FwUsage]:
    """Pass 1: one `noul` per check. Returns ({check_id: p}, usage).

    A check that still fails on its own (single-question 400) or comes back
    without a `noul` is MISSING from the returned dict and named in
    usage.errors; the pipeline buckets it ASK_A_LAWYER, never NOT_FLAGGED.
    """
    state = rune_state(doc)
    headers = {"x-session-affinity": session_id}
    usage = FwUsage()
    answers: dict = {}
    failed: list[str] = []
    for batch in batch_questions(_noul_questions(checks)):
        await _send_with_bisect(client, state, batch, headers, usage, answers, failed)
    probs: dict[str, float] = {}
    for cid, ans in answers.items():
        if isinstance(ans, dict) and isinstance(ans.get("noul"), (int, float)):
            probs[cid] = float(ans["noul"])
    for c in checks:
        if c.id not in probs:
            usage.errors.append(f"detect_missing:{c.id}")
    return probs, usage


async def locate(client: FwClient, checks: list[Check], doc: dict, session_id: str) -> tuple[dict, FwUsage]:
    """Pass 2: choice-over-sections hint for the given checks. Returns ({check_id: top3 sids}, usage).

    Short labels first; if a single choice question still exceeds the limit,
    retry once with bare "S001" labels; if that fails too, the hint is
    unavailable ([]). GLM still locates the clause in M2.
    """
    state = rune_state(doc)
    headers = {"x-session-affinity": session_id}
    usage = FwUsage()
    sections = doc["sections"]
    top3: dict[str, list[str]] = {c.id: [] for c in checks}

    async def _one(c: Check, short: bool) -> dict | None:
        qs = _choice_questions([c], sections, short=short)
        try:
            body = await client.post("/systemone", {"model": config.RUNE_MODEL, "state": state, "questions": qs},
                                     headers=headers, usage=usage)
            return body.get("answers") or {}
        except FwRetryable400:
            return None

    by_id = {c.id: c for c in checks}
    for batch in batch_questions(_choice_questions(checks, sections, short=True)):
        got: dict = {}
        failed: list[str] = []
        await _send_with_bisect(client, state, batch, headers, usage, got, failed)
        # only the questions that failed alone retry, with bare "S001" labels
        for cid in failed:
            if cid in got:
                continue
            ans = await _one(by_id[cid], short=False)
            if ans is not None:
                got.update(ans)
            else:
                usage.errors.append(f"hint_unavailable:{cid}")
        for cid, ans in got.items():
            if not isinstance(ans, dict) or "probabilities" not in ans:
                continue
            probs = ans["probabilities"]
            ranked = sorted((k for k in probs if k != NONE_OPTION), key=lambda k: -probs[k])
            top3[cid] = ranked[:3]
    return top3, usage
