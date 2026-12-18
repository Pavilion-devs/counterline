# Judging Counterline in 2 minutes

Everything below works in replay mode, with no API key. Replays are real runs of this code, recorded and served unmodified, and every one is badged **RECORDED REPLAY**.

To run it yourself instead of using the hosted demo:

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
REPLAY_ONLY=1 .venv/bin/uvicorn app.main:app --port 8000 --workers 1
```

Then open http://localhost:8000.

## The path

1. **Start.** Pick **Tickets.com sponsorship agreement**. The risk board fills in first, before the quotes arrive. The header shows Rune's server time and wall time for that run.
2. **Click Uncapped Liability.** The contract scrolls to the exact quote, highlighted. The badge says whether code found that text in the contract (verified, approximate, citation corrected, or not found). The money strip shows what a $250K claim would cost you against the fee.
3. **Draft counter-wording.** DeepSeek streams replacement wording, a plain explanation and a short email back to the client.
4. **Test wording with Rune.** Rune re-scores the whole contract with the new wording in place and says what changed, including side effects on other checks. Then **Download redlines (.docx)**.
5. **Compare.** Open **Compare v1 → v2** from Start (or the Compare tab). A revised contract: which flags were fixed, which are new, and which moves are too small to trust.
6. **Benchmark.** Every number on this page is read from the saved results of the CUAD test run, failures included.

## Also worth a look

- **PC Financial service agreement:** the fix loop where the wording works (Payment terms over 30 days, improved).
- **Morgan Stanley Investment Management trademark license agreement:** a wording Rune scores as riskier, shown as such rather than hidden.
- **Ask a lawyer:** rows the app couldn't prove. It says so instead of guessing.

Analysing your own contract needs live mode: copy `.env.example` to `.env`, add a Fireworks API key, and start without `REPLAY_ONLY`.

Not legal advice.
