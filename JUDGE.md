# Judging Counterline in 2 minutes

Everything below works in replay mode, with no API key. Replays are real runs of this code, recorded and served unmodified, and every one is badged **RECORDED REPLAY**.

Open **[counterline.xyz](https://counterline.xyz)** and follow the path below. Nothing to install. You can also upload your own contract there: live reviews share a small daily budget, and the recorded samples keep working if it runs out.

To run it yourself instead:

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
REPLAY_ONLY=1 .venv/bin/uvicorn app.main:app --port 8000 --workers 1
```

Then open http://localhost:8000.

## The path

1. **Start.** Pick **Tickets.com sponsorship agreement**. The risk board fills in first, before the quotes arrive. The header shows the board's wall time, Rune's own server time for the 18 checks, and the wall time for the full review in that run.
2. **Click Exclusivity.** The contract scrolls to the exact quote, highlighted. The badge says whether code found that text in the contract (verified, approximate, citation corrected, or not found).
3. **Click Uncapped Liability, then Draft counter-wording.** This row is Ask a lawyer: Rune isn't sure and GLM found no clause, so the app shows Rune's best guess for where it is instead of a quote. The recorded DeepSeek draft plays back: replacement wording, a plain explanation and a short email to the client.
4. **Test wording with Rune.** Rune re-scores the whole contract with the new wording in place and says what changed, including side effects on other checks. Then **Download redlines (.docx)**.
5. **Compare.** Open **Compare v1 → v2** from Start (or the Compare tab). A revised contract: which flags were fixed, which are new, and which moves are too small to trust.
6. **Benchmark.** Every number on this page is read from the saved results of the CUAD test run, failures included.

## Also worth a look

- **PC Financial service agreement:** deal numbers taken from verified quotes (payment terms against the monthly fee, and a late-payment what-if), and the fix loop where the wording works (Payment terms over 30 days, improved).
- **Morgan Stanley Investment Management trademark license agreement:** a wording Rune scores as riskier, shown as such rather than hidden.
- **Ask a lawyer:** rows the app couldn't prove. It says so instead of guessing.

To analyse your own contract on your own machine, use live mode: copy `.env.example` to `.env`, add a Fireworks API key, and start without `REPLAY_ONLY`.

Not legal advice.
