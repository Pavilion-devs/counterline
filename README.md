# Counterline

A contract stress-tester for freelancers and small studios. Drop in a client contract and, in about a second, you get a board of 18 checks: what's risky, what protects you, and what's just information. Then each flag has to prove itself: an exact quote that code finds in the contract, the right section, and the money at risk worked out in plain code. When the evidence isn't strong enough, it says **Ask a lawyer** instead of guessing.

**Rune finds it fast, GLM quotes it, code checks it, and anything unproven goes to "ask a lawyer".**

- **Live site:** [counterline.xyz](https://counterline.xyz)
- **Docs:** [counterline.xyz/docs](https://counterline.xyz/docs/)
- **Architecture:** [how the models and the code fit together](https://counterline.xyz/docs/#architecture)
- **Benchmark:** [results on 92 real contracts](BENCHMARK.md)
- **For judges:** [the 2-minute path](JUDGE.md)

![Opening a sample contract: the risk board fills in, then the Exclusivity clause is highlighted with its quote verified in section S002](docs/counterline.gif)

*A recorded replay of a real run, the same one you get in the [2-minute judge path](JUDGE.md).*

Not legal advice. It's a screening tool: a flag means "look at this", and "not flagged" means "below our review threshold", not "absent".

## Who it's for, and the time it saves

You're a freelancer or a small studio. A client sends a contract, wants it signed this week, and you don't have a lawyer on call. Either you read every page looking for the clause that hurts you, or you sign and hope.

| For the median contract in our benchmark | Time |
|---|---|
| Reading its 3,535 words once, at 238 words a minute | about 15 minutes (estimate) |
| Counterline: 18 checks, each flag backed by a quote checked against the contract | 4.3 seconds (measured) |

The contract length and the 4.3 s are medians over the 92 benchmark contracts; 238 words a minute is a typical adult reading speed. The 4.3 s doesn't include the deal numbers, so a full review in the app takes longer: 9 to 19 seconds in the recorded samples. You still read the clauses it flags. What you skip is hunting for them.

## What it does

- **Risk board in 0.425 s.** Fireworks Rune scores all 18 checks in one pass (median wall time over the 92 benchmark contracts; 0.0715 s of server time). The board appears while the slower steps are still running. The benchmark reuses one connection; a single review in the app also opens a new one, so expect about 1 to 2 s from far away. The header shows the wall time and Rune's own server time side by side.
- **Quotes you can trust.** GLM 5.3 Flash quotes the clause and names its section. Code then searches the contract for that exact text. A quote that isn't found is never shown as real; a quote found in a different section gets its citation corrected.
- **Money at risk, no model arithmetic.** Fees, caps, payment terms and renewal dates are kept only when a verified quote contains them. The dollar figures and what-if sliders are plain functions.
- **Counter-wording, checked.** DeepSeek V4.1 Flash Ultra-fast streams suggested wording. Rune then re-scores the whole contract with that wording in place and tells you whether it helped, did nothing, or made it worse, and whether any other check got worse.
- **v1 to v2.** Upload a revised contract and see which flags were fixed, which are new, and which moves are within Rune's measured run-to-run jitter.
- **A redline you can send.** "Proposed Redlines.docx" strikes the verified original wording and inserts the counter-wording.

## Try it

**Try it now: [counterline.xyz](https://counterline.xyz).** Open a recorded sample, or upload your own contract. Live reviews share a small daily budget; the samples always work.

The 2-minute path for judges is in [JUDGE.md](JUDGE.md). It runs in replay mode, with no API key.

Once the app is running, open **/docs** for the full setup guide, the architecture, and how Fireworks and Nexus were used.

Run it locally (Python 3.12):

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
REPLAY_ONLY=1 .venv/bin/uvicorn app.main:app --port 8000 --workers 1
```

Then open http://localhost:8000. Replay mode serves three real contracts with real recorded runs of this code, each badged **RECORDED REPLAY**.

**Live mode** analyses your own contracts. Copy `.env.example` to `.env`, add your Fireworks API key, and start the server without `REPLAY_ONLY`. Keep one worker: the document store lives in memory. To put it online, set `LIVE_DAILY_USD` and `LIVE_VISITOR_USD` so visitors can't spend more than you choose (see `.env.example`).

**Tests** run offline with no key: `.venv/bin/python -m pytest -q`.

## How it works

![Counterline architecture: scan with Rune, quote with GLM, verify in code, decide, then draft, test, redline and compare](docs/architecture.png)

The diagram is a real Excalidraw file: open [`static/docs/architecture.excalidraw`](static/docs/architecture.excalidraw) at excalidraw.com to edit it.

The server streams events (`meta`, `board`, `hints`, `confirm`, `numbers`, `done`) over SSE, so each part of the screen fills in as soon as its step finishes. The full API is in [docs/API.md](docs/API.md).

### Models and why

| Step | Model | Why |
|---|---|---|
| Detect (System 1) | `accounts/fireworks/models/rune` | One pass scores all 18 checks with a probability each. Best detection F1 of every arm we tested, in a fraction of a second. |
| Quote and locate (System 2) | `accounts/fireworks/models/glm-5p3-flash`, low reasoning effort | Returns the clause text and section for each check, plus the deal numbers, from one cached contract prefix. Only called for checks Rune puts in the review band or above. |
| Counter-wording | `accounts/fireworks/routers/deepseek-v4p1-flash-1214-ultrafast` | Starts writing in 0.66 s and streams at a median 632 tokens/s, so the suggestion arrives while you read. |
| Everything else | Python | Quote verification, buckets, money, dates, what-ifs, the v1/v2 diff and the `.docx` are deterministic code. |

### Model settings

| Call | Endpoint | Settings |
|---|---|---|
| Rune, all 18 checks | `/systemone` | Contract text as `state`, the 18 checks as `questions`. No sampling settings. |
| GLM, quotes and sections | `/chat/completions` | `temperature` 0, `reasoning_effort` low, `response_format` JSON, `max_tokens` 8192 |
| GLM, deal numbers | `/chat/completions` | Same as above |
| DeepSeek, counter-wording | `/chat/completions`, streamed | `temperature` 0.3, `reasoning_effort` none, `max_tokens` 900 |

Every call for one contract sends the same `x-session-affinity` header, so the contract text stays cached between steps. The thresholds that turn Rune's scores into buckets are in [`app/thresholds.json`](app/thresholds.json).

### When something fails

- **GLM errors or can't be read:** an unreadable reply is retried once with a larger token limit. If it still fails, the checks that needed it become **Ask a lawyer**, and Rune's board stands.
- **A quote isn't in the contract:** it's never shown as a quote. The check goes to **Ask a lawyer**.
- **Fireworks is busy:** rate limits and server errors are retried with a growing delay.
- **The quote check is slow:** after 20 seconds the app says so and keeps the board on screen. After 45 seconds it stops waiting, and those checks become **Ask a lawyer**. Reading the deal numbers has the same 45-second limit.
- **The connection drops:** the board stays, and the app names the steps that didn't finish.
- **The deal numbers fail:** the risk board and the quotes are unaffected.

## Benchmark

Measured on the CUAD test set: 92 real contracts with lawyer-supervised labels, 12 checks. Thresholds and the escalation rule were fitted on CUAD train and validation only, before the test set was used. Every number below is generated from saved JSON by `eval/report.py`; the full write-up, failures included, is [BENCHMARK.md](BENCHMARK.md).

| What | Result |
|---|---|
| Detection | Rune alone has the best macro F1, **0.83**, ahead of GLM 5.3 Flash alone (0.76 to 0.78). |
| Precision | When the app says CONFIRMED it's right **86%** of the time, against 68 to 69% for GLM alone. Recall for CONFIRMED alone is 0.74; most of the rest goes to Ask a lawyer rather than being hidden, and counting those, recall is **0.935**. |
| Speed | The 18-check board: **0.425 s** wall time, 0.0715 s server time (median). An LLM-only pass over 12 checks takes 5.2 s (GLM 5.3 Flash, low effort) to 26 s (thinking). |
| Citations | GLM 5.3 Flash alone cites the wrong section on **11%** of its quotes. The verifier corrects them in code (87% to 97% right section). |
| Uncapped liability | All 8 real cases flagged; 7 sent to Ask a lawyer rather than guessed. |
| Long contracts | Rune handled the 10 longest test contracts (up to 300,000 characters, about 69K tokens) in under 1 s of server time each, micro F1 about 0.9. Ten is a small sample. |
| Fix loop | Rune re-scores the contract with a suggested wording in **0.85 s** (median wall time). On 15 live DeepSeek suggestions: 10 improved, 1 borderline, 3 no change, 1 worse. Two deliberately weak wordings got no change, as they should. |
| Calibration | Rune's expected calibration error is 0.05, but it is overconfident between 0.5 and 0.9. The benchmark page shows the reliability plot. |
| Cost | About **$1** for the whole benchmark run, about $0.002 per contract. |

Wall times are measured end to end from Lagos, Nigeria. Server time is Fireworks' own processing time.

### Reproduce it

**Without a key, for free.** The raw model outputs are in the repo. These commands download CUAD, recompute every metric from those outputs and rewrite [BENCHMARK.md](BENCHMARK.md). `git diff` should come back empty.

```bash
bash scripts/get_data.sh
.venv/bin/python -m eval.run --summarize
.venv/bin/python -m eval.report
git diff --stat
```

**With a key, from scratch.** `eval.run` skips contracts it already has results for, so move the saved ones away first. This calls the models on all 92 contracts and costs about $0.75. Scores shift slightly between runs.

```bash
mkdir -p eval/results/local
mv eval/results/test_raw.jsonl eval/results/test_band_patch.jsonl eval/results/local/
.venv/bin/python -m eval.run
.venv/bin/python -m eval.report
```

Last run with Python 3.12.3, fastapi 0.168.2, uvicorn 0.58.0, httpx 0.29.0, python-docx 1.2.0 and pypdf 7.4.1.

## Limits

- **Not legal advice.** Counter-wording, explanations and the email draft are AI drafts for discussion; the `.docx` says so on its first page.
- **Benchmarked checks only.** The 12 CUAD checks are benchmarked. The 6 freelancer checks (payment terms, IP before payment, indemnification, kill fee, unilateral scope changes, unlimited revisions) aren't, because CUAD has no labels for them, and the app badges them that way.
- **Run-to-run variance.** Rune's scores move slightly between runs. The measured deadband (`eval/results/jitter.json`) marks any change smaller than it as "borderline" in the v1/v2 diff and the fix loop.
- **Numbers are verified, not recall-benchmarked.** A number is kept only if its quote is in the contract, is about that field, and contains the number. We haven't measured how often a real number is missed.
- **USD only.** Amounts in other currencies are dropped, never converted. Net-N payment terms use 30-day months.
- **The fix loop is a preview.** It reports "Rune's preview score with this wording". It never calls wording fixed or safe, and it never changes the board for the real contract.
- **Size.** Uploads up to 10 MB and 250,000 characters. Scanned PDFs without a text layer are refused.

## Privacy

- Contract text is held in memory only: 30 minutes, at most 50 documents. Nothing is written to disk.
- Logs hold timings and token counts, never contract text, file names or the API key.
- In live mode the text is sent to Fireworks serverless inference. In replay mode no model is called.

## Repository

| Path | What |
|---|---|
| `app/` | FastAPI server: ingest, Rune and GLM clients, quote verifier, buckets, money, diff, fix loop, redlines |
| `static/` | The web app: vanilla JavaScript modules, no build step |
| `samples/` | The three demo contracts and their recorded replays |
| `eval/` | Benchmark harness and the saved results behind every number |
| `tests/` | Offline test suite |
| `scripts/get_data.sh` | Downloads CUAD for the benchmark (not committed) |

## Data and licence

The benchmark and the three sample contracts come from the [Contract Understanding Atticus Dataset (CUAD)](https://www.atticusprojectai.org/cuad) by The Atticus Project, licensed CC BY 4.0. `samples/tickets_v2.txt` is an edited version of the Tickets.com contract, made to demonstrate the v1/v2 diff.

The code is MIT licensed; see [LICENSE](LICENSE).
