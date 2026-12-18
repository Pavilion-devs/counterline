"""M5a: every formula in app/money.py and every number check in app/numbers.py."""
from __future__ import annotations

from datetime import date

import pytest

from app import money, numbers
from app.money import Inputs

TODAY = date(2026, 12, 18)


def base(**kw) -> Inputs:
    d = dict(fee_amount=6000.0, fee_period="month", duration_months=12, payment_days=60,
             notice_days=30, renewal_term_months=12, start_date=date(2026, 1, 1), auto_renew=True)
    d.update(kw)
    return Inputs(**d)


# ---------------- building blocks

@pytest.mark.parametrize("period,amount,dur,expect", [
    ("month", 6000, 12, 6000), ("year", 120000, 12, 10000), ("week", 1200, 12, 1200 * 52 / 12),
    ("total", 24000, 6, 4000), ("total", 24000, None, None),
])
def test_monthly_fee(period, amount, dur, expect):
    got = money.monthly_fee(Inputs(fee_amount=amount, fee_period=period, duration_months=dur))
    assert got == pytest.approx(expect) if expect is not None else got is None


def test_total_value():
    assert money.total_value(base()) == 72000
    assert money.total_value(Inputs(fee_amount=24000, fee_period="total")) == 24000
    assert money.total_value(Inputs(fee_amount=6000, fee_period="month")) is None   # no duration


def test_add_months_clamps_month_end():
    assert money.add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert money.add_months(date(2026, 11, 15), 3) == date(2027, 2, 15)
    assert money.add_months(date(2026, 1, 1), 1.5) == date(2026, 2, 16)  # 1 month + 15 days


def test_cap_amount_kinds():
    assert money.cap_amount(base(cap_kind="amount", cap_value=50000)) == 50000
    assert money.cap_amount(base(cap_kind="fees_months", cap_value=12)) == 72000
    assert money.cap_amount(base(cap_kind="fees_multiple", cap_value=2)) == 144000
    assert money.cap_amount(base()) is None


# ---------------- headline lines

def test_renewal_line_rolls_forward_past_renewals():
    r = money.renewal_line(base(), TODAY)
    # term ends 2027-01-01; deadline 30 days earlier = 2026-12-02, already past -> next renewal
    assert r["available"] and r["renewals_already_passed"] == 1
    assert r["term_end"] == "2028-01-01" and r["deadline"] == "2027-12-02"
    assert r["text"] == "Cancel by 2027-12-02 or it renews for 12 months. (Assumes 1 earlier renewal happened.)"


def test_renewal_line_missing_inputs():
    r = money.renewal_line(base(start_date=None, notice_days=None), TODAY)
    assert not r["available"] and set(r["missing"]) == {"start_date", "notice_days"}


def test_liability_line_uncapped_and_ratio():
    u = money.liability_line(base(uncapped_confirmed=True))
    assert u["uncapped"] and u["text"] == "Liability uncapped vs a fee of $72,000."
    c = money.liability_line(base(cap_kind="amount", cap_value=36000))
    assert c["cap_to_fee"] == pytest.approx(0.5) and "0.50×" in c["text"]
    assert not money.liability_line(base())["available"]


def test_payment_line_net_n():
    p = money.payment_line(base(payment_days=90))
    assert p["months_outstanding"] == pytest.approx(3.0) and p["amount_outstanding"] == pytest.approx(18000)
    assert p["text"].startswith("Net-90 ≈ 3.0 months")


# ---------------- what-ifs

def test_whatif_cancel_half():
    w = money.whatif_cancel_half(base())
    assert w["planned_income_lost"] == 36000
    assert w["unpaid_at_cancellation"] == pytest.approx(12000)   # 2 months of $6k on net-60
    assert "No kill fee" in w["text"]
    assert "kill-fee clause was confirmed" in money.whatif_cancel_half(base(kill_fee_confirmed=True))["text"]


def test_whatif_pays_90_late():
    w = money.whatif_pays_late(base())
    assert w["days_unpaid"] == 150 and w["amount_outstanding"] == pytest.approx(30000)


def test_whatif_miss_notice():
    w = money.whatif_miss_notice(base(), TODAY)
    assert w["locked_months"] == 12 and w["committed_value"] == 72000
    assert w["next_deadline"] == "2028-12-02"


def test_whatif_claim_uncapped_vs_capped():
    u = money.whatif_claim(base(uncapped_confirmed=True))
    assert u["exposure"] == 250000 and u["exposure_to_fee"] == pytest.approx(250000 / 72000)
    c = money.whatif_claim(base(cap_kind="amount", cap_value=50000))
    assert c["exposure"] == 50000 and c["basis"] == "capped"
    assert not money.whatif_claim(base())["available"]


def test_whatif_ip_before_invoice():
    assert not money.whatif_ip_before_invoice(base())["available"]
    w = money.whatif_ip_before_invoice(base(ip_before_payment_confirmed=True))
    assert w["value_at_risk"] == pytest.approx(12000)      # last 60 days of $6k/month


def test_compute_all_has_three_lines_and_five_whatifs():
    out = money.compute_all(base(), TODAY)
    assert len(out["lines"]) == 3 and len(out["whatifs"]) == 5
    assert out["total_value"] == 72000


# ---------------- number-in-quote checks (numbers.py)

@pytest.mark.parametrize("value,quote,ok", [
    (90, "Client shall pay each invoice within ninety (90) days of receipt.", True),
    (60, "within sixty days after the invoice date", True),
    (30, "upon thirty (30) calendar days' prior written notice", True),
    (14, "with two weeks' notice", True),
    (45, "within forty-five days", True),
    (90, "within 60 days of receipt", False),
    (365, "at least one (1) year before", True),
])
def test_days_in_quote(value, quote, ok):
    assert numbers.days_in_quote(value, quote) is ok


@pytest.mark.parametrize("value,quote,ok", [
    (12, "renews for successive one (1) year terms", True),
    (12, "for a term of twelve (12) months", True),
    (24, "an initial term of two years", True),
    (6, "an initial term of two years", False),
])
def test_months_in_quote(value, quote, ok):
    assert numbers.months_in_quote(value, quote) is ok


@pytest.mark.parametrize("value,quote,ok", [
    (25000, "a fixed fee of $25,000 payable in two installments", True),
    (1500000, "shall not exceed $1.5 million in the aggregate", True),
    (5000, "a monthly retainer of 5,000 dollars", True),
    (25000, "a fixed fee of $2,500", False),
])
def test_money_in_quote(value, quote, ok):
    assert numbers.money_in_quote(value, quote) is ok


def test_multiple_and_date_in_quote():
    assert numbers.multiple_in_quote(2, "shall not exceed two (2) times the fees paid hereunder")
    assert not numbers.multiple_in_quote(3, "shall not exceed two (2) times the fees paid hereunder")
    assert numbers.date_in_quote("2026-01-15", "is entered into as of January 15, 2026 by and between")
    assert numbers.date_in_quote("2026-01-15", "effective 01/15/2026")
    assert not numbers.date_in_quote("2026-01-15", "effective upon signature by both parties")


# ---------------- field verification: value, quote in contract, number in quote

SECS = [("S001", 0, 80, "1. TERM. This Agreement is entered into as of January 15, 2026 and continues for twelve (12) months."),
        ("S002", 82, 160, "2. FEES. Client shall pay a monthly fee of $6,000. Invoices are due within sixty (60) days of receipt."),
        ("S003", 162, 260, "3. RENEWAL. This Agreement renews for successive one (1) year terms unless either party gives thirty (30) days notice.")]


def test_verify_fields_keeps_verified_and_drops_the_rest():
    parsed = {
        "fee": {"amount": 6000, "period": "month", "quote": "Client shall pay a monthly fee of $6,000.", "section": "S002"},
        "payment_days": {"value": 90, "quote": "Invoices are due within sixty (60) days of receipt.", "section": "S002"},
        "liability_cap": {"kind": "amount", "value": 1000000, "quote": "liability shall not exceed $1,000,000", "section": "S004"},
        "notice_days": {"value": 30, "quote": "renews for successive one (1) year terms unless either party gives thirty (30) days notice", "section": "S003"},
        "renewal_term_months": {"value": 12, "quote": "renews for successive one (1) year terms", "section": "S003"},
        "initial_term_months": {"value": "twelve", "quote": "continues for twelve (12) months", "section": "S001"},
        "start_date": {"value": "2026-01-15", "quote": "entered into as of January 15, 2026", "section": "S001"},
    }
    f = numbers.verify_fields(parsed, {"sections": SECS})
    assert f["fee"]["status"] == "verified"
    assert f["payment_days"] == {**f["payment_days"], "status": "dropped", "reason": "number_not_in_quote"}  # 90 vs sixty
    assert f["liability_cap"]["reason"] == "quote_not_found"          # invented quote
    assert f["initial_term_months"]["reason"] == "malformed_value"    # "twelve" is not a number
    assert f["notice_days"]["status"] == f["renewal_term_months"]["status"] == f["start_date"]["status"] == "verified"


def test_to_inputs_uses_only_verified_values_and_board_flags():
    fields = {"fee": {"status": "verified", "value": 6000.0, "period": "month", "true_section": "S002"},
              "payment_days": {"status": "dropped", "value": 90.0, "reason": "number_not_in_quote"}}
    rows = {"CUAD_UNCAPPED_LIABILITY": {"bucket": "CONFIRMED"}, "FRN_KILL_FEE": {"bucket": "ASK_A_LAWYER"}}
    inp = numbers.to_inputs(fields, rows)
    assert inp.fee_amount == 6000 and inp.payment_days is None
    assert inp.uncapped_confirmed and not inp.kill_fee_confirmed
    assert inp.sources == {"fee": "S002"}


def test_slider_overrides():
    inp = numbers.apply_overrides(base(), {"total_value": 50000, "duration_months": 10})
    assert money.total_value(inp) == 50000 and money.monthly_fee(inp) == 5000


def test_prompt_shares_the_m2_cached_prefix():
    from app import glm
    from app.checks import all_checks
    from app.ingest import make_doc
    doc = make_doc("1. TERM. Twelve months.\n\n2. FEES. $6,000 per month payable within sixty days. " * 5)
    a, b = glm.build_prompt(list(all_checks()), doc), numbers.build_prompt(doc)
    prefix = a[: a.index("CONTRACT>>>") + len("CONTRACT>>>")]
    assert b.startswith(prefix)


def test_no_llm_arithmetic_in_money_module():
    import inspect
    src = inspect.getsource(money)
    # the money module never calls a model: all arithmetic is plain Python over verified inputs
    assert "FwClient" not in src and "chat/completions" not in src and "from .fw" not in src


@pytest.mark.parametrize("value,quote,ok", [
    (12, "shall have the right to renew the Agreement for another year", True),
    (12, "renews for one additional year", True),
    (1, "extended by a month", True),
    (24, "renew the Agreement for another year", False),
])
def test_articles_count_as_one_unit(value, quote, ok):
    assert numbers.months_in_quote(value, quote) is ok


def test_fee_period_must_be_in_the_quote():
    secs = [("S001", 0, 99, "PC Financial shall pay a fixed service fee of USD 970,000 for each month of the term. "
                            "Separately, a one-time setup fee of $5,000 is due on signing.")]
    ok = numbers.verify_fields({"fee": {"amount": 970000, "period": "month",
                                        "quote": "a fixed service fee of USD 970,000 for each month of the term", "section": "S001"}},
                               {"sections": secs})["fee"]
    assert ok["status"] == "verified"
    bad = numbers.verify_fields({"fee": {"amount": 5000, "period": "month",
                                         "quote": "a one-time setup fee of $5,000 is due on signing", "section": "S001"}},
                                {"sections": secs})["fee"]
    assert bad["status"] == "dropped" and bad["reason"] == "period_not_in_quote"
    total = numbers.verify_fields({"fee": {"amount": 5000, "period": "total",
                                           "quote": "a one-time setup fee of $5,000 is due on signing", "section": "S001"}},
                                  {"sections": secs})["fee"]
    assert total["status"] == "verified"


def test_context_guard_termination_notice_is_not_a_renewal_notice():
    secs = [("S001", 0, 200, "Tickets may terminate this Agreement for any reason upon thirty (30) days' notice to MP3.com. "
                             "This Agreement renews for successive one (1) year terms unless either party gives sixty (60) days notice of non-renewal.")]
    wrong = numbers.verify_fields({"notice_days": {"value": 30, "section": "S001",
                                                   "quote": "Tickets may terminate this Agreement for any reason upon thirty (30) days' notice"}},
                                  {"sections": secs})["notice_days"]
    assert wrong["status"] == "dropped" and wrong["reason"] == "context_not_in_quote"
    right = numbers.verify_fields({"notice_days": {"value": 60, "section": "S001",
                                                   "quote": "unless either party gives sixty (60) days notice of non-renewal"}},
                                  {"sections": secs})["notice_days"]
    assert right["status"] == "verified"


def test_optional_renewal_is_not_described_as_automatic():
    r = money.renewal_line(base(auto_renew=False), TODAY)
    assert r["available"] and "or it renews" not in r["text"] and r["text"].startswith("Renewal decision due by 2027-12-02")
    assert not money.whatif_miss_notice(base(auto_renew=False), TODAY)["available"]


def test_auto_renew_flag_comes_from_verified_quotes():
    auto = numbers.to_inputs({"renewal_term_months": {"status": "verified", "value": 12,
                                                      "quote": "This Agreement automatically renews for successive twelve (12) month terms"}})
    opt = numbers.to_inputs({"renewal_term_months": {"status": "verified", "value": 12,
                                                     "quote": "Tickets shall have the right to renew the Agreement for another year"}})
    assert auto.auto_renew and not opt.auto_renew
