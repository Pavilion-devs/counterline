"""Deterministic money, dates and what-ifs. Pure functions over
VERIFIED numbers only — no LLM arithmetic. Every result says which inputs it used
and is None (with the missing inputs named) when an input isn't available.

Inputs (all optional, all verified upstream):
  fee_amount, fee_period ("total" | "month" | "year" | "week")
  duration_months       initial term length
  payment_days          net-N payment terms
  cap_kind              "amount" | "fees_months" | "fees_multiple"
  cap_value             dollars | number of months of fees | multiple of total fees
  notice_days           notice to stop a renewal
  renewal_term_months   length of each renewal
  start_date            ISO date
Plus booleans from the board: uncapped_confirmed, uncapped_ask_lawyer, ip_before_payment_confirmed,
kill_fee_confirmed.

Scope (M5a.1, review #13): numbers are verified per quote in code, NOT recall-benchmarked;
USD only; a month is 30 days for net-N and a week is 52/12 of a month.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date

DAYS_PER_MONTH = 30          # a deliberate simplification: "net-N ≈ N/30 months"
CLAIM_AMOUNT = 250_000       # the default what-if claim
MAX_RENEWAL_STEPS = 600      # renewals rolled forward one by one before jumping ahead in bulk

UNCAPPED_REVIEW_CAVEAT = ("A possible uncapped-liability clause is flagged for lawyer review: "
                          "carve-outs may exceed this cap.")


@dataclass
class Inputs:
    fee_amount: float | None = None
    fee_period: str | None = None
    duration_months: float | None = None
    payment_days: float | None = None
    cap_kind: str | None = None
    cap_value: float | None = None
    notice_days: float | None = None
    renewal_term_months: float | None = None
    start_date: date | None = None
    uncapped_confirmed: bool = False
    uncapped_ask_lawyer: bool = False  # Uncapped Liability is ASK_A_LAWYER on the board (review #7)
    ip_before_payment_confirmed: bool = False
    kill_fee_confirmed: bool = False
    auto_renew: bool = False        # a verified quote shows the renewal is automatic
    sources: dict = field(default_factory=dict)   # field -> section id of its verified quote


def _need(inp: Inputs, *names) -> list[str]:
    return [n for n in names if getattr(inp, n) in (None, "")]


# ---------------------------------------------------------------- building blocks

def monthly_fee(inp: Inputs) -> float | None:
    """Fee per month. A one-off ("total") fee needs the term length to spread it."""
    if inp.fee_amount is None or not inp.fee_period:
        return None
    per = inp.fee_period
    if per == "month":
        return inp.fee_amount
    if per == "year":
        return inp.fee_amount / 12
    if per == "week":
        return inp.fee_amount * 52 / 12
    if per == "total" and inp.duration_months:
        return inp.fee_amount / inp.duration_months
    return None


def total_value(inp: Inputs) -> float | None:
    """Contract value over the initial term."""
    if inp.fee_amount is None or not inp.fee_period:
        return None
    if inp.fee_period == "total":
        return inp.fee_amount
    m = monthly_fee(inp)
    return m * inp.duration_months if (m is not None and inp.duration_months) else None


def add_months(d: date, months: float) -> date:
    """Calendar month arithmetic (whole months; a fractional part is added as 30-day steps)."""
    whole = int(months)
    y, m = divmod(d.month - 1 + whole, 12)
    year, month = d.year + y, m + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    out = date(year, month, day)
    frac_days = round((months - whole) * DAYS_PER_MONTH)
    return date.fromordinal(out.toordinal() + frac_days) if frac_days else out


def cap_amount(inp: Inputs) -> float | None:
    """Liability cap in dollars, computed from the verified cap terms."""
    if inp.cap_kind == "amount" and inp.cap_value is not None:
        return inp.cap_value
    if inp.cap_kind == "fees_months" and inp.cap_value is not None:
        m = monthly_fee(inp)
        return m * inp.cap_value if m is not None else None
    if inp.cap_kind == "fees_multiple" and inp.cap_value is not None:
        t = total_value(inp)
        return t * inp.cap_value if t is not None else None
    return None


# ---------------------------------------------------------------- the three headline lines

def renewal_line(inp: Inputs, today: date) -> dict:
    """'Cancel by DATE or it renews for N months.' Rolls forward through renewals
    already past, so the deadline shown is the next one from `today`."""
    missing = _need(inp, "start_date", "duration_months", "notice_days", "renewal_term_months")
    if missing:
        return {"id": "renewal", "available": False, "missing": missing}
    bad = [n for n in ("duration_months", "notice_days", "renewal_term_months") if getattr(inp, n) <= 0]
    if bad:
        return {"id": "renewal", "available": False, "missing": [f"a positive {n}" for n in bad]}
    try:
        end = add_months(inp.start_date, inp.duration_months)
        renewals = 0
        notice = int(inp.notice_days)

        def _deadline(e: date) -> date:
            return date.fromordinal(e.toordinal() - notice)

        while _deadline(end) < today:
            if renewals >= MAX_RENEWAL_STEPS:
                # jump ahead in whole renewal terms instead of looping (review #9).
                # The jump must never overshoot: a deadline past today would skip real
                # renewals (review M5b.1 #4). Whole months jump by calendar months;
                # fractional terms use 31-day months, which can only underestimate.
                # The candidate is checked before it is applied; halve until it fits.
                m = inp.renewal_term_months
                if float(m).is_integer() and m >= 1:
                    behind = (today.year - end.year) * 12 + (today.month - end.month)
                    skip = max(1, behind // int(m) - 1)
                else:
                    skip = max(1, int((today - end).days / (m * 31)) - 1)
                cand = add_months(end, m * skip)
                while skip > 1 and _deadline(cand) >= today:
                    skip //= 2
                    cand = add_months(end, m * skip)
                if _deadline(cand) < today:      # still behind today: safe to jump
                    end = cand
                    renewals += skip
            nxt = add_months(end, inp.renewal_term_months)
            if nxt <= end:       # a renewal shorter than a day never advances
                return {"id": "renewal", "available": False, "missing": ["a renewal term of at least one day"]}
            end = nxt
            renewals += 1
        deadline = date.fromordinal(end.toordinal() - int(inp.notice_days))
    except (OverflowError, ValueError):
        return {"id": "renewal", "available": False, "missing": ["dates within a computable range"]}
    n = _num(inp.renewal_term_months)
    months = f"{n} month{'s' if n != '1' else ''}"
    if inp.auto_renew:
        text = f"Cancel by {deadline.isoformat()} or it renews for {months}."
    else:
        text = (f"Renewal decision due by {deadline.isoformat()} ({_num(inp.notice_days)} days before the term ends "
                f"on {end.isoformat()}); a renewal runs {months}.")
    if renewals:
        text += (f" (Assumes {renewals} earlier renewal{'s' if renewals != 1 else ''} "
                 f"{'happened' if inp.auto_renew else 'were exercised'}.)")
    return {"id": "renewal", "available": True, "deadline": deadline.isoformat(), "term_end": end.isoformat(),
            "renewal_months": inp.renewal_term_months, "renewals_already_passed": renewals,
            "days_left": (deadline - today).days, "auto_renew": inp.auto_renew, "text": text}


def liability_line(inp: Inputs) -> dict:
    """'Liability uncapped vs a fee of $X', or the cap ÷ fee ratio."""
    tv = total_value(inp)
    cap = cap_amount(inp)
    if inp.uncapped_confirmed:
        text = (f"Liability uncapped vs a fee of {_usd(tv)}." if tv is not None else
                "Liability is uncapped (confirmed clause). The contract value couldn't be verified, so no ratio.")
        out = {"id": "liability", "available": True, "uncapped": True, "fee_total": tv, "text": text}
        if cap is not None:   # both exist: a general cap with an uncapped carve-out (review #7)
            out["cap"] = cap
            out["text"] += (f" A general cap of {_usd(cap)} is also stated, but the confirmed uncapped "
                            "clause sits outside it.")
        return out
    caveat = UNCAPPED_REVIEW_CAVEAT if inp.uncapped_ask_lawyer else None
    if cap is not None:
        out = {"id": "liability", "available": True, "uncapped": False, "cap": cap, "fee_total": tv}
        if tv:
            out["cap_to_fee"] = cap / tv
            out["text"] = f"Liability cap {_usd(cap)} = {cap / tv:.2f}× the contract value of {_usd(tv)}."
        else:
            out["text"] = f"Liability cap {_usd(cap)} (contract value not verified, so no ratio)."
        if caveat:
            out["caveat"] = caveat
            out["text"] += " " + caveat
        return out
    out = {"id": "liability", "available": False, "missing": ["liability cap"] + ([] if tv is not None else ["contract value"])}
    if caveat:
        out["note"] = "A possible uncapped-liability clause is flagged for lawyer review."
    return out


def payment_line(inp: Inputs) -> dict:
    """'Net-N ≈ N/30 months of unpaid work outstanding.'"""
    if inp.payment_days is None:
        return {"id": "payment", "available": False, "missing": ["payment_days"]}
    months = inp.payment_days / DAYS_PER_MONTH
    m = monthly_fee(inp)
    out = {"id": "payment", "available": True, "payment_days": inp.payment_days, "months_outstanding": months}
    if m is not None:
        amt, capped = _cap_at_contract(m * months, inp)
        out["amount_outstanding"], out["capped_at_contract_value"] = amt, capped
        out["text"] = (f"Net-{_num(inp.payment_days)} ≈ {months:.1f} months of unpaid work outstanding "
                       + (f"(up to {_usd(amt)}, the full contract)." if capped else
                          f"(≈ {_usd(amt)} at {_usd(m)}/month)."))
    else:
        out["text"] = f"Net-{_num(inp.payment_days)} ≈ {months:.1f} months of unpaid work outstanding."
    return out


def _cap_at_contract(amount: float, inp: Inputs) -> tuple[float, bool]:
    """Unpaid work can't exceed what the whole contract pays (review #6)."""
    tv = total_value(inp)
    if tv is not None and amount > tv:
        return tv, True
    return amount, False


# ---------------------------------------------------------------- what-ifs (4–6)

def whatif_cancel_half(inp: Inputs) -> dict:
    tv = total_value(inp)
    if tv is None:
        return {"id": "cancel_at_50", "available": False, "missing": ["contract value"]}
    lost = 0.5 * tv
    out = {"id": "cancel_at_50", "available": True, "title": "Client cancels at 50%",
           "planned_income_lost": lost, "kill_fee_confirmed": inp.kill_fee_confirmed}
    m = monthly_fee(inp)
    if m is not None and inp.payment_days is not None:
        unpaid = min(lost, m * inp.payment_days / DAYS_PER_MONTH)
        out["unpaid_at_cancellation"] = unpaid
        tail = f" Up to {_usd(unpaid)} of finished work may still be unpaid on net-{_num(inp.payment_days)} terms."
    else:
        tail = ""
    protect = (" A kill-fee clause was confirmed: check it covers this." if inp.kill_fee_confirmed
               else " No kill fee was confirmed.")
    out["text"] = f"You lose {_usd(lost)} of planned income (half of {_usd(tv)}).{tail}{protect}"
    return out


def whatif_pays_late(inp: Inputs, days_late: int = 90) -> dict:
    m = monthly_fee(inp)
    missing = _need(inp, "payment_days") + ([] if m is not None else ["monthly fee"])
    if missing:
        return {"id": "pays_90_late", "available": False, "missing": missing}
    days = inp.payment_days + days_late
    owed, capped = _cap_at_contract(m * days / DAYS_PER_MONTH, inp)
    amount = f"up to {_usd(owed)} (the full contract)" if capped else _usd(owed)
    return {"id": "pays_90_late", "available": True, "title": f"Client pays {days_late} days late",
            "days_unpaid": days, "amount_outstanding": owed, "capped_at_contract_value": capped,
            "text": f"You'd be carrying {amount} of unpaid work for {_num(days)} days "
                    f"(net-{_num(inp.payment_days)} + {days_late} days late ≈ {days / DAYS_PER_MONTH:.1f} months)."}


def whatif_miss_notice(inp: Inputs, today: date, days_missed: int = 5) -> dict:
    r = renewal_line(inp, today)
    if not r["available"]:
        return {"id": "miss_renewal_notice", "available": False, "missing": r["missing"]}
    m = monthly_fee(inp)
    committed = m * inp.renewal_term_months if m is not None else None
    deadline = date.fromisoformat(r["deadline"])
    missed_on = date.fromordinal(deadline.toordinal() + days_missed)
    next_exit = add_months(date.fromisoformat(r["term_end"]), inp.renewal_term_months)
    next_deadline = date.fromordinal(next_exit.toordinal() - int(inp.notice_days))
    if not inp.auto_renew:
        return {"id": "miss_renewal_notice", "available": False,
                "missing": ["a verified automatic-renewal clause (this renewal looks optional)"]}
    n = _num(inp.renewal_term_months)
    text = (f"Send notice on {missed_on.isoformat()} ({days_missed} days late) and you're in for another "
            f"{n} month{'s' if n != '1' else ''}; the next chance to leave is {next_deadline.isoformat()}.")
    if committed is not None:
        text += f" That commits {_usd(committed)} of work at the current rate."
    return {"id": "miss_renewal_notice", "available": True, "title": f"Renewal notice missed by {days_missed} days",
            "locked_months": inp.renewal_term_months, "committed_value": committed,
            "next_deadline": next_deadline.isoformat(), "text": text}


def whatif_claim(inp: Inputs, claim: float = CLAIM_AMOUNT) -> dict:
    tv = total_value(inp)
    cap = cap_amount(inp)
    if inp.uncapped_confirmed:
        exposure, basis = claim, "uncapped"
    elif cap is not None:
        exposure, basis = min(claim, cap), "capped"
    else:
        out = {"id": "claim_250k", "available": False, "missing": ["liability cap (or a confirmed uncapped clause)"]}
        if inp.uncapped_ask_lawyer:
            out["note"] = "A possible uncapped-liability clause is flagged for lawyer review."
        return out
    out = {"id": "claim_250k", "available": True, "title": f"A {_usd(claim)} claim",
           "claim": claim, "exposure": exposure, "basis": basis}
    if cap is not None:
        out["cap"] = cap
    if tv:
        out["exposure_to_fee"] = exposure / tv
        times = f" — {exposure / tv:.1f}× what the contract pays you ({_usd(tv)})"
    else:
        times = ""
    if basis == "uncapped":
        out["text"] = f"With liability uncapped, you could owe the full {_usd(claim)}{times}."
        if cap is not None:
            out["text"] += f" (The general {_usd(cap)} cap doesn't cover the uncapped clause.)"
    else:
        out["text"] = f"The cap limits you to {_usd(exposure)}{times}."
        if inp.uncapped_ask_lawyer:
            # never reassure while Uncapped Liability is unresolved: show both numbers
            out["caveat"] = UNCAPPED_REVIEW_CAVEAT
            out["exposure_if_uncapped"] = claim
            out["text"] += f" {UNCAPPED_REVIEW_CAVEAT} If it applies, you could owe the full {_usd(claim)}."
    return out


def whatif_ip_before_invoice(inp: Inputs) -> dict:
    if not inp.ip_before_payment_confirmed:
        return {"id": "ip_before_final_invoice", "available": False,
                "missing": ["a confirmed 'IP transfers before payment' clause"]}
    tv = total_value(inp)
    m = monthly_fee(inp)
    if m is not None and inp.payment_days is not None:
        days = max(inp.payment_days, DAYS_PER_MONTH)   # at least the final month's invoice
        at_risk = m * days / DAYS_PER_MONTH
        if tv is not None:
            at_risk = min(tv, at_risk)
        basis = f"the last {_num(days)} days of work"
    elif tv is not None:
        at_risk, basis = tv, "the whole fee (no payment terms verified)"
    else:
        return {"id": "ip_before_final_invoice", "available": False, "missing": ["contract value"]}
    return {"id": "ip_before_final_invoice", "available": True, "title": "IP is claimed before the final invoice",
            "value_at_risk": at_risk,
            "text": f"The client would own the work while {_usd(at_risk)} ({basis}) is still unpaid, so you'd lose your leverage to collect it."}


def compute_all(inp: Inputs, today: date) -> dict:
    """Everything M5a shows, from verified inputs only."""
    return {
        "monthly_fee": monthly_fee(inp), "total_value": total_value(inp), "cap_amount": cap_amount(inp),
        "lines": [renewal_line(inp, today), liability_line(inp), payment_line(inp)],
        "whatifs": [whatif_cancel_half(inp), whatif_pays_late(inp), whatif_miss_notice(inp, today),
                    whatif_claim(inp), whatif_ip_before_invoice(inp)],
        "today": today.isoformat(),
    }


def _usd(x: float) -> str:
    return f"${x:,.0f}"


def _num(x: float) -> str:
    return str(int(x)) if float(x).is_integer() else f"{x:g}"
