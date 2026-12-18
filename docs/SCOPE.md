# Scope and limits

What the tool does and doesn't claim. The README and the UI repeat these points; keep the three in step.

## Not legal advice
This is a screening tool. A flag means "look at this"; NOT_FLAGGED means "below our review threshold", not "absent". Anything uncertain goes to **Ask a lawyer**.

## Clause flags (the board)
- Benchmarked on CUAD for the 12 CUAD checks only (`BENCHMARK.md`). The 6 freelancer checks aren't benchmarked, and the UI badges them that way.
- Rune's scores vary from run to run. The measured deadband (`eval/results/jitter.json`) is used in the v1 → v2 diff: a bucket flip with |Δp| under it is badged "borderline (within measured run-to-run jitter)".

## Deal numbers, money and what-ifs (M5a)
- **Verified per quote, not recall-benchmarked.** A number is kept only if its quote is really in the contract, is about that field, and contains the number. We haven't measured how often a number that *is* in the contract gets missed: a missed number simply isn't shown, and the what-ifs that need it say which input is missing.
- **USD only.** An amount in another currency (€, £, EUR, GBP, …) is dropped with the reason `non_usd_currency`. It's never converted or read as dollars.
- **30-day months.** Net-N payment terms are read as N/30 months, and a weekly fee as 52/12 weeks per month. Calendar dates (renewal deadlines) use real calendar months.
- Unpaid-work exposure is capped at the contract's total value.
- When Uncapped Liability is flagged as **Ask a lawyer**, every cap figure carries a caveat, and the $250K claim shows both the capped and uncapped amounts. The money panel never reassures while that question is open.

## Counter-wording and redlines (M5b)
- The counter-wording, explanation and email are AI drafts for discussion. The "Proposed Redlines.docx" addendum says so on its first page.
- Only a **verified, exact** quote is ever struck through as the original wording. Approximate or unverified quotes are never presented as the contract's text.
