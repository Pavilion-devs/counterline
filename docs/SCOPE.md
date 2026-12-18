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

## Wording previews (M5c, the verified fix loop)
- A preview re-scores the contract **with the wording in place** using Rune Pass 1 (candidate and original run concurrently, fresh sessions). It is "Rune's preview score with this wording. Not legal advice, and not re-checked by GLM."
- It never says "fixed", "safe" or "verified by a lawyer", and it **never changes the board's buckets** for the real contract: it's a preview of a hypothetical v2.
- A band change within the measured run-to-run deadband is labelled **borderline** in either direction, and wording that doesn't help is shown as not helping (`no_change`, `worse`). Labels say where the score ended up: an improvement that only reaches the review band, or a big move that stays inside it, is said as such.
- **Side effects are checked:** any other check that gets worse with the new wording is named, split by kind: "This wording may add risk: …" / "may weaken protection: …". Each variant is scored once, so a side effect can also be Rune's run-to-run jitter on that check (11 of 255 non-target checks, 4.3%, in the live evidence).
- In replay mode only recorded previews are served; anything else says "Live mode, local with your key".

## Recorded replays (M5d)
- Replays are real runs of this code, recorded by `eval/record_replays.py` and served unmodified; every payload says **RECORDED REPLAY**.
- The three recorded fix-loop previews were **chosen** to show each outcome (improved, no change, and a wording Rune scores as riskier); each records how many attempts it took. They are demos, not statistics: the fix-loop numbers come only from `eval/results/fixloop_live.json`.
- Without a key, analysing your own contract, custom wording and anything not recorded answer "Live mode, local with your key".
