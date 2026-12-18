"""M5a.1 fix pass: one test per repro in the M5a review (findings #1-#11, #14, #15, #17)."""
from __future__ import annotations

import asyncio
import json
import math
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app import money, numbers
from app.ingest import make_doc
from app.money import Inputs

TODAY = date(2026, 12, 18)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("REPLAY_ONLY", "1")
    from app.main import app
    return TestClient(app, raise_server_exceptions=False)


def V(value, **kw):
    return {"status": "verified", "value": value, **kw}


RENEWAL_FIELDS = {"start_date": V("2026-01-01"), "initial_term_months": V(12),
                  "notice_days": V(30), "renewal_term_months": V(12)}


# ---------------------------------------------------------------- #1 whatif validation -> 400, never 500

@pytest.mark.parametrize("body", [
    {"overrides": {"total_value": "abc"}},
    {"overrides": {"total_value": True}},
    {"overrides": {"duration_months": 1e9}, "fields": RENEWAL_FIELDS},
    {"overrides": {"total_value": -5}},
    {"overrides": {"duration_months": 0}},
    {"fields": {"start_date": V("not-a-date")}},
    {"fields": {"fee": V("abc", period="month")}},
    {"fields": {"fee": V(1000, period="total"), "initial_term_months": V(-5)}},
    {"fields": {**RENEWAL_FIELDS, "notice_days": V(999999)}},
    {"fields": {**RENEWAL_FIELDS, "renewal_term_months": V(-1)}},
    {"fields": {"fee": V(1000, period="fortnight")}},
    {"fields": {"liability_cap": V(5, kind="fees_months_typo")}},
    {"fields": {"start_date": V("0001-01-01")}},
])
def test_1_whatif_rejects_bad_input_with_400(client, body):
    r = client.post("/api/whatif", json=body)
    assert r.status_code == 400, r.text


def test_1_wrong_body_shape_is_a_422_from_the_schema(client):
    assert client.post("/api/whatif", json={"overrides": "not-an-object"}).status_code == 422


def test_1_whatif_ignores_null_and_non_verified_entries(client):
    r = client.post("/api/whatif", json={"fields": {"fee": None, "payment_days": {"status": "dropped", "value": "x"}}})
    assert r.status_code == 200
    assert r.json()["computed"]["monthly_fee"] is None


def test_1_bool_override_is_not_a_number():
    with pytest.raises(ValueError):
        numbers.validate_overrides({"total_value": True})
    assert numbers.validate_overrides({"total_value": 30000, "duration_months": 6, "other": 1}) == \
        {"total_value": 30000.0, "duration_months": 6.0}


def test_1_to_inputs_never_raises_on_garbage():
    inp = numbers.to_inputs({"fee": None, "start_date": V("nope"), "notice_days": V(float("inf")),
                             "payment_days": "x"}, rows="not-a-dict")
    assert inp.fee_amount is None and inp.start_date is None and inp.notice_days is None


# ---------------------------------------------------------------- #2 inf / nan

@pytest.mark.parametrize("raw", ["inf", "1e309", "nan", "-inf", float("inf"), float("nan"), True])
def test_2_f_rejects_non_finite(raw):
    assert numbers._f(raw) is None


def test_2_money_in_quote_rejects_inf():
    assert not numbers.money_in_quote(float("inf"), "fee is $100")
    assert not numbers.money_in_quote(float("nan"), "fee is $100")


def _doc(*paras):
    return make_doc("\n\n".join(paras + ("Filler clause with enough words to make a real section here.",) * 3))


@pytest.mark.parametrize("amount", ["inf", "1e309", "nan", 1e13])
def test_2_infinite_or_huge_fee_never_verifies(amount):
    doc = _doc("The fee payable is $100 in total.")
    f = numbers.verify_fields({"fee": {"amount": amount, "period": "total",
                                       "quote": "The fee payable is $100 in total.", "section": "S001"}}, doc)["fee"]
    assert f["status"] == "dropped" and f["reason"] == "malformed_value"
    assert f["value"] is None or math.isfinite(f["value"])
    json.dumps(f, allow_nan=False)                    # nothing non-JSON reaches the SSE stream


def test_2_whatif_overflow_is_400_not_500(client):
    r = client.post("/api/whatif", json={"fields": {"fee": V(1e308, period="month"), "initial_term_months": V(10)}})
    assert r.status_code == 400


def test_2_sse_refuses_nan():
    from app.main import _sse
    with pytest.raises(ValueError):
        _sse("numbers", {"x": float("nan")})


# ---------------------------------------------------------------- #3 dates

@pytest.mark.parametrize("iso,quote,ok", [
    ("2026-01-31", "dated January 15, 2026", False),               # wrong day
    ("2026-05-01", "either party may terminate in 2026", False),   # "may" the verb
    ("2026-03-15", "the 15th march of progress 2026", False),      # "march" the noun
    ("2026-01-15", "ref 12026 January 15", False),                 # year inside a bigger number
    ("2026-03-15", "effective 15/03/2026", True),                  # DD/MM when day > 12
    ("2026-01-15", "entered into as of January 15, 2026", True),
    ("2026-01-15", "made this 15th day of January, 2026", True),
    ("2026-01-15", "dated 15 Jan. 2026", True),
    ("2019-04-01", 'entered into on April. 1st 2019 ("Effective Date")', True),   # OPERALTD's wording
    ("2026-09-01", "effective Sept. 1, 2026", True),
    ("2026-01-15", "dated 01/15/2026", True),
    ("2026-01-15", "dated 2026-01-15", True),
    ("2026-03-05", "dated 05/03/2026", False),                     # ambiguous: read as May 3 (US)
])
def test_3_date_in_quote(iso, quote, ok):
    assert numbers.date_in_quote(iso, quote) is ok


# ---------------------------------------------------------------- #4 auto-renew

@pytest.mark.parametrize("quote,auto", [
    ("This Agreement shall not automatically renew unless both parties agree in writing.", False),
    ("This Agreement does not automatically renew.", False),
    ("The term expires unless extended by mutual written consent.", False),
    ("Tickets shall have the right to renew for one additional year.", False),
    ("This Agreement will not be renewed unless the parties sign a new order with 30 days notice.", False),
    ("This Agreement automatically renews for successive twelve (12) month terms", True),
    ("renews for successive one (1) year terms unless either party gives thirty (30) days notice", True),
    ("unless either party gives sixty (60) days notice of non-renewal", True),
    ("the term shall be extended automatically for one year", True),
])
def test_4_auto_renew_evidence(quote, auto):
    assert numbers.auto_renew_evidence(quote) is auto


def test_4_negated_renewal_never_says_or_it_renews():
    fields = {**RENEWAL_FIELDS, "notice_days": V(30, quote="This Agreement does not automatically renew.")}
    inp = numbers.to_inputs(fields)
    assert not inp.auto_renew
    assert "or it renews" not in money.renewal_line(inp, TODAY)["text"]
    assert not money.whatif_miss_notice(inp, TODAY)["available"]


# ---------------------------------------------------------------- #5 total vs rate

@pytest.mark.parametrize("quote,ok", [
    ("$8,500 per month", False), ("$50 per hour", False), ("$50/hr", False), ("a monthly retainer of $2,000", False),
    ("a fixed fee of $5,000, payable monthly", True), ("a total fee of $12,000", True),
    ("The fee payable is $100 in total.", True), ("not to exceed $20,000 billed at $100 per hour", True),
])
def test_5_total_period_rejects_rates(quote, ok):
    assert numbers.period_in_quote("total", quote) is ok


# ---------------------------------------------------------------- #6 exposure capped at contract value

def test_6_short_fixed_fee_exposure_never_exceeds_contract():
    inp = Inputs(fee_amount=5000, fee_period="total", duration_months=1, payment_days=90)
    p = money.payment_line(inp)
    assert p["amount_outstanding"] == 5000 and p["capped_at_contract_value"]
    assert "up to $5,000, the full contract" in p["text"]
    w = money.whatif_pays_late(inp)
    assert w["amount_outstanding"] == 5000 and "up to $5,000 (the full contract)" in w["text"]


def test_6_long_contract_not_capped():
    inp = Inputs(fee_amount=6000, fee_period="month", duration_months=12, payment_days=60)
    assert money.payment_line(inp)["amount_outstanding"] == pytest.approx(12000)
    assert not money.payment_line(inp)["capped_at_contract_value"]


# ---------------------------------------------------------------- #7 uncapped liability in ASK_A_LAWYER

def test_7_cap_with_uncapped_ask_lawyer_gets_caveat_and_both_numbers():
    fields = {"liability_cap": V(10000, kind="amount", quote="liability shall not exceed $10,000")}
    inp = numbers.to_inputs(fields, {"CUAD_UNCAPPED_LIABILITY": {"bucket": "ASK_A_LAWYER"}})
    assert inp.uncapped_ask_lawyer and not inp.uncapped_confirmed
    w = money.whatif_claim(inp)
    assert w["exposure"] == 10000 and w["exposure_if_uncapped"] == 250000
    assert "lawyer review" in w["caveat"] and "$250,000" in w["text"]
    line = money.liability_line(inp)
    assert line["available"] and line["caveat"] == money.UNCAPPED_REVIEW_CAVEAT


def test_7_uncapped_confirmed_keeps_the_general_cap():
    inp = Inputs(fee_amount=10000, fee_period="total", cap_kind="amount", cap_value=10000, uncapped_confirmed=True)
    line = money.liability_line(inp)
    assert line["uncapped"] and line["cap"] == 10000 and "general cap of $10,000" in line["text"]
    w = money.whatif_claim(inp)
    assert w["basis"] == "uncapped" and w["cap"] == 10000


def test_7_no_cap_but_ask_lawyer_is_mentioned():
    inp = Inputs(uncapped_ask_lawyer=True)
    assert "lawyer review" in money.whatif_claim(inp)["note"]
    assert "lawyer review" in money.liability_line(inp)["note"]


def test_7_whatif_endpoint_takes_ask_lawyer_checks(client):
    r = client.post("/api/whatif", json={"fields": {"liability_cap": V(10000, kind="amount")},
                                         "ask_lawyer_checks": ["CUAD_UNCAPPED_LIABILITY"]}).json()
    claim = {w["id"]: w for w in r["computed"]["whatifs"]}["claim_250k"]
    assert claim["caveat"] and claim["exposure_if_uncapped"] == 250000
    both = client.post("/api/whatif", json={"fields": {"liability_cap": V(10000, kind="amount")},
                                            "ask_lawyer_checks": ["CUAD_UNCAPPED_LIABILITY"],
                                            "confirmed_checks": ["CUAD_UNCAPPED_LIABILITY"]}).json()
    assert {w["id"]: w for w in both["computed"]["whatifs"]}["claim_250k"]["basis"] == "uncapped"  # CONFIRMED wins


# ---------------------------------------------------------------- #8 Net 30

def test_8_net_30_without_days_counts_for_payment_only():
    assert numbers.days_in_quote(30, "Invoices are payable Net 30.", allow_net=True)
    assert numbers.days_in_quote(45, "payment terms: net-45", allow_net=True)
    assert not numbers.days_in_quote(30, "Invoices are payable Net 30.")           # renewal notice can't use it


def test_8_verify_fields_accepts_net_30_payment():
    doc = _doc("Invoices are payable Net 30 from the date of invoice.")
    f = numbers.verify_fields({"payment_days": {"value": 30, "section": "S001",
                                                "quote": "Invoices are payable Net 30 from the date of invoice."}}, doc)
    assert f["payment_days"]["status"] == "verified"


# ---------------------------------------------------------------- #9 renewal roll-forward

def test_9_old_monthly_contract_rolls_to_a_future_deadline():
    inp = Inputs(start_date=date(1995, 1, 1), duration_months=1, renewal_term_months=1, notice_days=15, auto_renew=True)
    r = money.renewal_line(inp, TODAY)
    assert r["available"] and r["days_left"] >= 0 and date.fromisoformat(r["deadline"]) >= TODAY
    assert r["renewals_already_passed"] > 200 and "earlier renewals happened" in r["text"]
    w = money.whatif_miss_notice(inp, TODAY)
    assert date.fromisoformat(w["next_deadline"]) > TODAY


def test_9_non_positive_renewal_term_is_unavailable():
    for bad in (0, -1):
        r = money.renewal_line(Inputs(start_date=date(2026, 1, 1), duration_months=12, renewal_term_months=bad,
                                      notice_days=30), TODAY)
        assert not r["available"]


def test_9_optional_renewal_says_if_exercised():
    inp = Inputs(start_date=date(2024, 1, 1), duration_months=12, renewal_term_months=12, notice_days=30)
    assert "were exercised" in money.renewal_line(inp, TODAY)["text"]


# ---------------------------------------------------------------- #10 failure paths keep board flags

def test_10_extraction_failed_keeps_uncapped_headline():
    class Junk:
        async def post(self, *a, **k):
            return {"choices": [{"message": {"content": "not json"}}]}
    doc = _doc("Some clause.")
    out = asyncio.run(numbers.extract(Junk(), doc, "s", rows={"CUAD_UNCAPPED_LIABILITY": {"bucket": "CONFIRMED"}},
                                      today=TODAY))
    assert out["status"] == "extraction_failed"
    line = {l["id"]: l for l in out["computed"]["lines"]}["liability"]
    assert line["uncapped"]


def test_10_pipeline_exception_path_has_computed():
    from tests.test_e0 import FakeFw, _collect, _doc as e0doc, _probs
    from app.fw import FwError
    fw = FakeFw(_probs(CUAD_GOVERNING_LAW=0.99),
                [{"CUAD_GOVERNING_LAW": {"present": False, "section": None, "quote": None, "explanation": None}},
                 FwError(503, "down")])
    evs = asyncio.run(_collect(fw, e0doc(), with_numbers=True))
    n = next(e for e in evs if e["event"] == "numbers")["data"]
    assert n["status"] == "error" and len(n["computed"]["lines"]) == 3 and len(n["computed"]["whatifs"]) == 5
    assert n["scope"] == numbers.SCOPE and any("USD only" in x for x in n["scope"])


# ---------------------------------------------------------------- #11 / #17 multiples

@pytest.mark.parametrize("value,quote,ok", [
    (1, "capped at 50% of the total fees paid", False),
    (1, "capped at one-half of the total fees paid", False),
    (1, "shall not exceed the total fees paid under this Agreement", True),
    (2, "twice the total fees paid", True),
    (2, "double the fees paid", True),
    (3, "three (3) times the fees paid", True),
    (3, "treble damages", True),
])
def test_11_17_multiple_in_quote(value, quote, ok):
    assert numbers.multiple_in_quote(value, quote) is ok


def test_17_dollar_cap_without_contract_value_is_still_shown():
    line = money.liability_line(Inputs(cap_kind="amount", cap_value=10000))
    assert line["available"] and line["cap"] == 10000 and "contract value not verified" in line["text"]


# ---------------------------------------------------------------- #13 USD only

def test_13_non_usd_amount_is_reported_as_such():
    doc = _doc("The fee payable is €5,000 in total.")
    f = numbers.verify_fields({"fee": {"amount": 5000, "period": "total", "section": "S001",
                                       "quote": "The fee payable is €5,000 in total."}}, doc)["fee"]
    assert f["status"] == "dropped" and f["reason"] == "non_usd_currency"


# ---------------------------------------------------------------- #14 escalation resume

def test_14_escalation_resume_retries_exception_rows():
    # collect() needs live GLM calls, so check the resume filter in its source (as eval/run.py does)
    import inspect
    from eval import escalation
    assert 'if not r.get("exception")' in inspect.getsource(escalation.collect)


# ---------------------------------------------------------------- #15 wording

def test_15_one_month_renewal_is_singular():
    inp = Inputs(start_date=date(2026, 12, 1), duration_months=1, renewal_term_months=1, notice_days=5, auto_renew=True)
    t = money.whatif_miss_notice(inp, date(2026, 12, 1))["text"]
    assert "another 1 month;" in t and "1 months" not in t


def test_15_main_docstring_lists_numbers_event():
    from app import main
    assert "numbers" in main.__doc__.split("GET  /api/stream")[1].splitlines()[0]
    assert "`flags`" not in main.WhatIfRequest.__doc__
