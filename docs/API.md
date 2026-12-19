# API reference

The engine's whole surface: every endpoint, every SSE event, the exact JSON shapes, what each field means, and the states a screen has to handle (loading, partial, error, replay). The UI design is built from this file. Every example is real output, cut down where marked `…`: the recordings in `samples/replays/` and the end-to-end runs in `eval/results/e2e_*.json`.

The product name comes from one constant (`app/config.py` `PRODUCT_NAME`, served by `/health`). Don't type it into the UI.

## Conventions

- **Two modes.**
  - **Live:** a `FIREWORKS_API_KEY` is set and `REPLAY_ONLY` isn't. The user's own contract is analysed.
  - **Replay:** no key, or `REPLAY_ONLY=1`. Only the recorded samples work.
  - A **sample id** (`tickets`, `operaltd`, `msdirect`, plus the v2 id `tickets_v2`) is never a live `doc_id`. So the follow-up endpoints (`stream`, `negotiate`, `preview`, `redlines`) serve that sample's recordings in either mode.
- **Replay never answers with a raw 404/409.** Anything that isn't recorded gets the **live-only envelope**:
  ```json
  {"available": false, "live_only": true, "message": "Live mode, local with your key: this isn't in the recorded replay."}
  ```
  JSON endpoints return it with status 200. Streaming endpoints send it as one SSE event, `live_only`, and then close. Always check `available === false` before reading other fields.
- **Spending limits (public server only).** With `LIVE_DAILY_USD` or `LIVE_VISITOR_USD` set, every model call is metered. Once a limit is reached, or too many jobs are running, `analyze` and `preview` answer `429` with a sentence in `detail`, and the streaming endpoints send one `error` event with the same sentence in `message`. Show it as it is. Work that has started always finishes, and recorded samples are never limited.
- **Request size.** A body over 11 MB is refused with `413` before it's read, and one without a `Content-Length` with `411`.
- **Recorded data says so.** Every recorded payload carries `"recorded_replay": true, "badge": "RECORDED REPLAY"`: the stream's `meta.replay`, the negotiate `meta`, each preview, the manifest, and a first-page line in the `.docx`. Show the badge wherever replayed data is on screen.
- **Units are in the field names.**
  - `*_server_s` is Fireworks server-processing time, summed over that step's calls (compute, not elapsed).
  - `*_wall_s` is elapsed time measured from where the server runs (Lagos for every recorded number).
  - `cost_usd` is the Fireworks spend for that step.
  - Say "server time" or "wall time", never just "time".
- **Scores.** `p` is Rune's probability for the check, 0–1, rounded to 4 decimals. `null` means Rune returned no score: show "no score", never 0.
- **Check polarity.**
  - `risk`: a clause you'd rather not have. Lower is better.
  - `protective`: a protection you want. Higher is better; CONFIRMED means the protection was found.
  - `info`: governing law, assignment. No better or worse.
- **Buckets.**
  - `CONFIRMED`: Rune and a quote verified in code agree.
  - `ASK_A_LAWYER`: uncertain, and the reason says why.
  - `NOT_FLAGGED`: below the review threshold. That isn't a guarantee the clause is absent.
- **Untrusted text.** Every string that comes from a contract or a model (`sections`, `quote`, `explanation`, `parts`, `delta.text`, `label`, …) must be rendered as text (`textContent` or DOM nodes), never as HTML.
- **SSE framing:** `event: <name>\ndata: <one JSON object>\n\n`. JSON never contains NaN or Infinity.

## Endpoints

| Method + path | What it does | Replay mode |
|---|---|---|
| `GET /health` | Server status and product name | same |
| `GET /api/docs` | Interactive API page (FastAPI's own). `/docs` is the product's setup guide | same |
| `GET /api/samples` | The sample contracts, and what's recorded for each | same |
| `POST /api/analyze` | Start an analysis of the user's contract (or a v2 of one) | live-only envelope |
| `GET /api/stream/{doc_id}` | SSE: the analysis | a sample id streams its recording; anything else gets the `live_only` event |
| `GET /api/replay/{sample_id}` | SSE: a recorded analysis, as recorded | same; an unknown id gets the `live_only` event |
| `POST /api/whatif` | Recompute money and what-ifs (sliders), pure arithmetic | same (no key needed) |
| `GET /api/negotiate/{doc_id}/{check_id}` | SSE: DeepSeek explanation, counter-wording and email | recorded events, or the `live_only` event |
| `POST /api/preview/{doc_id}/{check_id}` | Fix loop: Rune re-scores the contract with the wording | recorded preview, or the envelope |
| `GET /api/redlines/{doc_id}` | "Proposed Redlines.docx" | the recorded `.docx`, or the envelope |
| `GET /api/benchmark` | The generated benchmark summary | same |

---

### `GET /health`
```json
{"ok": true, "live": false, "replay_only": true, "product": "Counterline", "description": "contract stress-tester"}
```
- `live`: a key is configured and live analysis is possible.
- `replay_only`: replay is forced, even with a key.
- Use `product` and `description` for the page title and header.

### `GET /api/samples`
A list with one entry per sample:
```json
{"id": "tickets", "title": "TICKETSCOMINC_06_22_1999-EX-10.22-SPONSORSHIP AGREEMENT",
 "display_title": "Tickets.com sponsorship agreement",
 "blurb": "Sponsorship agreement between Tickets.com and MP3.com.",
 "chars": 8080,
 "replay": {"stream": true, "v2": "tickets_v2", "advice": ["CUAD_UNCAPPED_LIABILITY"],
            "previews": ["CUAD_UNCAPPED_LIABILITY"], "redlines": true}}
```
- `replay` lists what a judge can open for this sample without a key:
  - `v2`: the id to stream for the v1 → v2 diff (`null` when there isn't one)
  - `advice` / `previews`: the check ids with recorded counter-wording and a recorded preview
  - `redlines`: whether a recorded `.docx` exists
- `replay` is `null` if nothing is recorded.
- `title` is the CUAD file name — show `display_title` instead. It's derived from the contract's own text (the first party and the agreement type), not the file name; the same goes for `blurb`, a one-line "parties + agreement type" sentence ("Service agreement between PC Financial and Mobimagic."). `blurb` is `null` when the parties couldn't be found in the text; `display_title` falls back to `title`.

### `POST /api/analyze`
Multipart form. Send exactly one of these, plus an optional `prev_doc_id`:
- `file`: PDF, DOCX or TXT, at most 10 MB
- `text`: pasted contract text

**Live, 200:**
```json
{"doc_id": "7c5a0556-…", "session_id": "3f4528c8-…", "mode": "live", "prev_doc_id": null}
```
Then open `GET /api/stream/{doc_id}`.

**v2 upload:** send `prev_doc_id` = the v1 `doc_id`, after v1's stream has finished. You get a new `doc_id` and the same `session_id`, and the v2 stream adds the diff events.

**Errors (live):**
| Status | When |
|---|---|
| 400 | No file or text, or the file couldn't be read: a scanned PDF, an unsupported type, too short, too long. `detail` is a user-facing sentence |
| 404 | `prev_doc_id` unknown or expired (in-memory store: 30 min, 50 docs) |
| 409 | v1's analysis hasn't finished yet |
| 413 | Upload over 10 MB |

**Replay, 200:** no `doc_id` is created.
```json
{"available": false, "live_only": true,
 "message": "Analysing your own contract needs live mode: run it locally with your FIREWORKS_API_KEY. The recorded samples work without a key.",
 "samples": ["msdirect", "operaltd", "tickets"]}
```

### `GET /api/stream/{doc_id}` and `GET /api/replay/{sample_id}`
Server-sent events. The order is fixed:

```
v1:  meta → board → hints → [system2_error] → confirm → numbers → done
v2:  meta → text_diff → board → hints → [system2_error] → confirm → diff → numbers → done
any step can instead end the stream with: error
replay, not recorded: live_only
```

The board arrives first: Rune Pass 1 alone, in well under a second. Hints, verification and numbers fill in afterwards. Live recorded example (`samples/replays/tickets.jsonl`): `board` at 1.61 s wall, `done` at 18.8 s wall.

#### `meta`
```json
{"doc_id": "051c00fc-1a72-405f-9716-a78029d46bae", "session_id": "65b4cc98-7640-427e-afe5-3f5076c9882c",
 "sections": [["S001", "1\n\nCONFIDENTIAL TREATMENT HAS BEEN REQUESTED …"], ["S002", "SPONSORSHIP AGREEMENT\n\nThis Sponsorship Agreement …"], …],
 "warnings": [], "filename_kind": "text", "sample": "tickets",
 "thresholds": {"provisional": false, "source": "Tuned by eval/tune.py on CUAD train only …", "splits": {…}, "no_escalation_source": "…"},
 "prev_doc_id": null,
 "replay": {"recorded_replay": true, "badge": "RECORDED REPLAY", "product": "Counterline",
            "recorded_on": "2026-12-18", "sample_id": "tickets", "v1": null}}
```
- `sections`: `[id, text]`, the contract split into sections. Every other section reference (`hint`, `true_section`, `cited_section`, `section_id`, `v1_section`, `v2_section`) points into this list. This is the text to show and highlight.
- `warnings`: user-facing strings, e.g. a long contract over 120K characters.
- `filename_kind`: `pdf`, `docx` or `text`.
- `sample`: the sample id, or `null` for the user's own contract.
- `thresholds`: where the review thresholds came from (provenance for the "how we decide" pill).
- `replay`: only in recordings. Show the badge from it.
  - `sample_id`: the id to pass to `negotiate`, `preview` and `redlines`. In a recording, `doc_id` is the original run's id and is **not** usable.
  - `v1`: on a v2 recording, the sample it was diffed against.

#### `text_diff` (v2 only, code-only, sent before any model call)
```json
{"changes": [{"op": "changed", "v1_section": "S007", "v2_section": "S007", "v1_text": "…", "v2_text": "…",
              "words": [{"op": "equal", "text": "… 7. No Consequential "}, {"op": "delete", "text": "Damages."},
                        {"op": "insert", "text": "Damages;"}, …,
                        {"op": "insert", "text": " In no event shall either party's total liability … exceed the total fees paid hereunder in the twelve (12) months preceding the claim."}]}],
 "stats": {"equal": 8, "changed": 1, "added": 0, "removed": 0, "moved_ids": 0}, "identical": false}
```
- `op` is `changed`, `added` (`v1_section: null`) or `removed` (`v2_section: null`).
- `words` is a word-level diff of a changed section: `equal`, `delete` or `insert`.
- `identical: true` means no edits at all: any later bucket flip comes from the models, not the text.

#### `board` (Rune Pass 1, all 18 checks)
```json
{"checks": [{"id": "CUAD_UNCAPPED_LIABILITY", "name": "Uncapped Liability", "group": "CUAD", "polarity": "risk",
             "severity": "high", "benchmarked": true, "p": 0.7982, "verifying": true},
            {"id": "CUAD_IP_OWNERSHIP_ASSIGNMENT", "name": "IP Ownership Assignment", "group": "CUAD", "polarity": "risk",
             "severity": "high", "benchmarked": true, "p": 0.0, "verifying": false}, …],
 "timings": {"pass1_server_s": 0.045, "pass1_wall_s": 1.61}, "cost_usd": 0.000168, "requests": 1, "missing": []}
```
- `group`: `CUAD` (12 checks) or `Freelancer` (6 freelancer checks). Use `benchmarked` for the "not benchmarked" tag, not the group name: the 6 `Freelancer` checks have `benchmarked: false`.
- `benchmarked`: whether the check is covered by the benchmark.
- `severity`: `high`, `med` or `low`.
- `verifying: true`: a GLM verification is running for this check. Show it as pending until `confirm` arrives.
- `missing`: check ids Rune returned no score for (`p: null`).
- `requests`: Rune HTTP calls (more than 1 when a long contract is batched).
- The board carries **scores only** — no `band` and no bucket. `band` and `bucket` arrive with `confirm`.

#### `hints` (Rune Pass 2: where each gated check most likely is)
```json
{"hints": {"CUAD_UNCAPPED_LIABILITY": ["S007", "S008", "S006"], "CUAD_EXCLUSIVITY": ["S002", "S008", "S005"], …},
 "timings": {"server_s": 0.041, "wall_s": 0.533}, "cost_usd": 0.000139}
```
- Up to 3 section ids per check, most likely first. Use them to scroll to a clause before the verified quote arrives.
- **Partial:** `{"hints": {}, "error": "FwError"}` means hints failed. They're optional, so the analysis continues.

#### `system2_error` (optional, partial state)
```json
{"message": "system2: FwError: …"}
```
GLM verification failed. Every check that needed it comes back in `confirm` as `ASK_A_LAWYER` / `verification_failed`. The board's scores still stand.

#### `confirm` (the buckets: GLM quote, checked in code)
```json
{"rows": {"CUAD_EXCLUSIVITY": {
    "id": "CUAD_EXCLUSIVITY", "name": "Exclusivity", "group": "CUAD", "polarity": "risk", "severity": "med",
    "benchmarked": true, "p": 0.9993, "band": "high", "hint": ["S002", "S008", "S005"],
    "bucket": "CONFIRMED", "reason": "", "escalated": false,
    "why_it_matters": "Exclusive dealing commits your whole capacity to one client, …",
    "present": true, "cited_section": "S002", "true_section": "S002",
    "quote_status": "verified", "quote_approx": false, "quote_start": 487, "quote_end": 584,
    "quote": "Tickets shall be MP3.com's exclusive partner/source for sports, entertainment, and travel tickets",
    "explanation": "Tickets.com is locked in as the exclusive ticket source, …"}, …},
 "bucket_counts": {"ASK_A_LAWYER": 4, "NOT_FLAGGED": 7, "CONFIRMED": 7},
 "timings": {"system2_server_s": 5.766, "system2_wall_s": 6.476}, "cost_usd": 0.000734}
```
One row per check, all 18.
- **Rune's score**
  - `band`: where `p` sits against the check's thresholds: `below` (not reviewed), `mid` (the review band) or `high`.
- **The bucket**
  - `bucket` and `reason`. For `ASK_A_LAWYER`, `reason` is one of:
    - `uncertain`: mid band, GLM found nothing
    - `uncertain_unverified`: mid band, the quote wasn't verified
    - `quote_not_found`: GLM said present, but its quote isn't in the contract
    - `models_disagree`: Rune is high, GLM says absent
    - `mid_band_verified_review`: a check whose escalations aren't reliable enough, so it goes to a lawyer
    - `verification_failed`: GLM error, or Rune returned no score (`p: null`)
  - `NOT_FLAGGED` has reason `below_review_threshold`. `CONFIRMED` has `""`, or `escalated` with `escalated: true` (mid band, confirmed by a verified quote).
- **GLM's answer and the quote check**
  - `present`: GLM's answer (`null` if GLM wasn't asked, or failed).
  - `cited_section`: where GLM said the quote is. `true_section`: where code found it. They differ when the verifier corrected GLM's citation.
  - `quote_status`:
    - `verified`: exact, in the cited section
    - `corrected`: exact, but in another section
    - `approx`: a near match, **not** the contract's own words
    - `not_found`
    - `null`: no quote
  - `quote_approx: true`: never present the quote as verbatim, and never strike it through.
  - `quote_start` / `quote_end`: character offsets of the quote inside `true_section`'s text (from `meta.sections`). Use them to highlight it.
  - `quote` and `explanation`: only when GLM found the clause.
- **v2 rows also have**
  - `system2`: `reused_v1`, `rerun` or `not_needed`
  - `system2_why`: e.g. `band_changed:mid->high`, `clause_edited`, `quote_edited`, `reused:quote_unchanged`, `reused:absent_and_stable`, `not_verified_in_v1`, `absent_but_p_moved`

#### `diff` (v2 only)
```json
{"prev_doc_id": "051c00fc-…",
 "checks": [{"id": "CUAD_CAP_ON_LIABILITY", "name": "Cap On Liability", "polarity": "protective", "severity": "high",
             "status": "fixed", "bucket_v1": "ASK_A_LAWYER", "bucket_v2": "CONFIRMED", "reason_v1": "uncertain", "reason_v2": "",
             "bucket_flip": true, "p_v1": 0.026, "p_v2": 0.9997, "dp": 0.9737, "borderline": false, "badge": null,
             "edit_touched_clause": true, "section_v1": null, "section_v2": "S007"}, …],
 "summary": {"fixed": 2, "newly_added": 0, "unchanged": 16, "bucket_flips": 2, "borderline": 0, "untouched_flips": 0},
 "deadband": {"value": 0.1616, "rule": "max(0.10, 2 x pairwise p95 |dp|)", "p95_abs_dp": 0.0808, "source": "eval/results/jitter.json"},
 "system2_rerun": ["CUAD_CAP_ON_LIABILITY"], "system2_reused": ["CUAD_ANTI_ASSIGNMENT", …]}
```
- **Per check**
  - `status`:
    - `fixed`: the concern is gone in v2
    - `newly_added`: a new concern
    - `unchanged`
  - "Concern" means: a risk flagged CONFIRMED or ASK_A_LAWYER, or a protection not CONFIRMED.
  - `badge`:
    - `"borderline (within measured run-to-run jitter)"`: the bucket flipped, but |Δp| is under the deadband
    - `"the edit didn't touch this clause: the change comes from the models, not the text"`: the bucket flipped, but the edit didn't touch the clause holding the evidence (`edit_touched_clause: false`)
    - `null`: no badge
- **`summary`**
  - Counts per status, plus `bucket_flips`, `borderline` and `untouched_flips`.
  - For the headline, exclude `untouched_flips` and borderline flips.

#### `numbers` (M5a: deal numbers → money and what-ifs)
```json
{"status": "ok",
 "fields": {"fee": {"quote": "PC Financial shall pay to Mobimagic a fixed service fee in the amount of 970,000 United States Dollars (USD 970,000) for each month",
                    "cited_section": "S004", "value": 970000.0, "period": "month", "quote_status": "verified", "true_section": "S004", "status": "verified"},
            "liability_cap": {"quote": "NEITHER PARTIES' TOTAL CUMULATIVE LIABILITY … WILL NOT EXCEED THE AGGREGATE AMOUNT OF FEES AND EXPENSES OWED …",
                              "value": 1.0, "kind": "fees_multiple", "status": "dropped", "reason": "number_not_in_quote", …},
            "notice_days": {"status": "absent"}, …},
 "scope": ["Deal numbers are verified per quote in code; their extraction is not recall-benchmarked …", "USD only: …", "A month is 30 days for net-N payment terms …"],
 "computed": {"monthly_fee": 970000.0, "total_value": null, "cap_amount": null, "today": "2026-12-18",
              "lines": [{"id": "renewal", "available": false, "missing": ["…"]}, {"id": "liability", "available": false, "missing": ["…"]},
                        {"id": "payment", "available": true, "payment_days": 45.0, "months_outstanding": 1.5, "amount_outstanding": 1455000.0,
                         "capped_at_contract_value": false, "text": "Net-45 ≈ 1.5 months of unpaid work outstanding (≈ $1,455,000 at $970,000/month)."}],
              "whatifs": [{"id": "pays_90_late", "available": true, "title": "Client pays 90 days late", "days_unpaid": 135.0,
                           "amount_outstanding": 4365000.0, "capped_at_contract_value": false,
                           "text": "You'd be carrying $4,365,000 of unpaid work for 135 days (net-45 + 90 days late ≈ 4.5 months)."}, …]},
 "timings": {"server_s": 10.326, "wall_s": 10.696}, "cost_usd": 0.000501}
```
- **`status`**
  - `ok`
  - `extraction_failed`: GLM's answer was unusable
  - `error`: the call failed; `message` says why
  - `fields` may be empty, and `computed` is still filled from the board's flags.
- **`fields`**: the 7 deal numbers.
  - Names: `fee` (+ `period`: `total`, `month`, `year`, `week`), `payment_days`, `liability_cap` (+ `kind`: `amount`, `fees_months`, `fees_multiple`), `notice_days`, `renewal_term_months`, `initial_term_months`, `start_date` (ISO date).
  - Each has a `status`:
    - `verified`: the quote is in the contract, is about this field, and contains the number
    - `dropped`, with a `reason`: `malformed_value`, `quote_not_found`, `context_not_in_quote`, `number_not_in_quote`, `period_not_in_quote` or `non_usd_currency`
    - `absent`: GLM found nothing
  - **Only `verified` values are used for money.** You may show a dropped value only as "found but not verified", with its reason.
- **`computed`**: the results, all from code; no model does arithmetic.
  - 3 `lines`: `renewal`, `liability` and `payment`.
  - 5 `whatifs`: `cancel_at_50`, `pays_90_late`, `miss_renewal_notice`, `claim_250k` and `ip_before_final_invoice`.
  - Each is `available: true` with `text` and its numbers, or `available: false` with `missing` (named inputs) and sometimes a `note`.
  - When Uncapped Liability is ASK_A_LAWYER, cap figures carry a caveat, and `claim_250k` shows both `exposure` and `exposure_if_uncapped`.
- **`scope`**: three sentences to show with the money panel.
- **v2 only**
  - `changed_vs_v1`: `{field: {v1, v2, v1_detail, v2_detail, edit_touched_clause}}` for verified values that differ. `edit_touched_clause: false` means the value moved without the edit touching its clause: extraction variance. Real example (`tickets_v2`): `notice_days` went `null → 30` with `edit_touched_clause: false`, while `liability_cap` went `null → 12` months of fees with `true`.
  - Or `changed_vs_v1: null` with `changed_vs_v1_skipped: "v1_numbers_not_ok" | "v2_numbers_not_ok"`.

#### `done`
```json
{"timings": {"pass1_server_s": 0.045, "pass1_wall_s": 1.611, "total_server_s": 16.178, "total_wall_s": 18.806},
 "cost_usd": 0.001235, "bucket_counts": {"ASK_A_LAWYER": 4, "NOT_FLAGGED": 7, "CONFIRMED": 7}, "errors": []}
```
- `total_wall_s` is elapsed time from start to done. Pass 2 and GLM overlap, so it's not a sum.
- `errors`: short codes of the optional steps that failed (`hints: …`, `numbers: …`). The analysis is still complete.

#### `error` (ends the stream)
```json
{"message": "Pass 1 failed: FwError: …"}
```
No board could be built, so nothing else follows. Offer a retry.

#### `live_only` (replay: not recorded)
The live-only envelope as the only event.

### `POST /api/whatif`
JSON body:
```json
{"fields": {…the numbers event's fields…}, "confirmed_checks": ["CUAD_UNCAPPED_LIABILITY"],
 "ask_lawyer_checks": [], "overrides": {"total_value": 50000, "duration_months": 12}}
```
- `fields`: only entries with `status: "verified"` are used.
- `confirmed_checks` / `ask_lawyer_checks`: the board's CONFIRMED / ASK_A_LAWYER check ids. CONFIRMED wins if a check is in both.
- `overrides`: the sliders, all optional: 0 < `total_value` ≤ 1e12, 0 < `duration_months` ≤ 1200.

Response (200):
```json
{"overrides": {"duration_months": 12.0},
 "computed": {"monthly_fee": 8500.0, "total_value": 102000.0, "cap_amount": null, "today": "2026-12-18",
              "lines": [{"id": "liability", "available": true, "uncapped": true, "fee_total": 102000.0, "text": "Liability uncapped vs a fee of $102,000."}, …],
              "whatifs": [{"id": "claim_250k", "available": true, "title": "A $250,000 claim", "claim": 250000, "exposure": 250000,
                           "basis": "uncapped", "exposure_to_fee": 2.450980392156863,
                           "text": "With liability uncapped, you could owe the full $250,000: 2.5× what the contract pays you ($102,000)."}, …]}}
```
It has the same shape as `numbers.computed`. Bad input returns 400 with a sentence in `detail`, never a 500, e.g. `{"detail": "total_value must be a number greater than 0 and at most 1e+12"}`. No model is called, so it works in replay mode.

### `GET /api/negotiate/{doc_id}/{check_id}` (SSE)
DeepSeek writes three plain-text parts for one **eligible** row:
- a risk that's CONFIRMED or ASK_A_LAWYER, or
- a protection that isn't CONFIRMED.

Never for info checks.

```
meta → delta* → done        (or meta → … → error; replay not recorded: live_only)
```
- **`meta`**
  ```json
  {"check_id": "FRN_PAYMENT_TERMS", "model": "accounts/fireworks/routers/deepseek-v4p1-flash-1214-ultrafast",
   "mode": "amend", "section": "S004",
   "recorded_replay": true, "badge": "RECORDED REPLAY", "product": "Counterline", "recorded_on": "2026-12-18", "sample_id": "operaltd"}
  ```
  - `mode: "amend"`: the clause has an exact verified quote, and the counter-wording replaces it.
  - `mode: "add"`: a missing protection, or a quote that isn't exact. The counter-wording is a clause to add.
  - `section`: where it applies.
  - The badge fields are in recordings only.
- **`delta`**: `{"text": "EX"}`, `{"text": "PLANATION: The client"}`, … Raw streamed text in labelled sections (`EXPLANATION:`, `COUNTER-WORDING:`, `EMAIL:`). Show it as it arrives (as text). The parsed parts come in `done`.
- **`done`**
  ```json
  {"parts": {"explanation": "The client gets 45 days after confirming the invoice before payment is due, …",
             "counter_wording": "PC Financial shall pay within 30 days after the date of the invoice. …",
             "email": "Subject: Requested change to payment terms\n\nHi [Client name],\n\n…"},
   "timing": {"ttft_s": 0.673, "ttft_content_s": 0.673, "finish_reason": "stop", "wall_s": 0.993, "total_s": 0.994,
              "output_tokens": 251, "tokens_per_s_after_first": 784.4},
   "truncated": false, "cost_usd": 0.000492}
  ```
  - A missing part is `""`.
  - `truncated: true`: the model hit its token limit. Say "cut short, check before use".
  - `ttft_content_s`: time to the first visible token.
  - `tokens_per_s_includes_reasoning: true` may appear on the throughput fallback.
  - The stored wording is what `preview` and `redlines` use next.
- **`error`**: `{"message": "FwError: …"}`. Nothing is stored.

**HTTP errors (live):**
| Status | When |
|---|---|
| 404 | Unknown or expired doc, unknown check, or the analysis hasn't finished |
| 400 | The row isn't eligible |

Wording is always an AI draft for discussion, not legal advice.

### `POST /api/preview/{doc_id}/{check_id}` (the verified fix loop)
- **Body (optional):** `{"wording": "…"}`, the user's own wording: plain text, at most 4,000 characters, control characters stripped. Without a body, the stored counter-wording is used.
- **What it does:** the contract is rebuilt in code with the wording in place:
  - `mode: "amend"`: the exact verified quote is replaced
  - `mode: "add"`: the wording is appended to `section_id`
- Rune Pass 1 then scores the new version and the original **concurrently** (fresh sessions).
- **The board is never changed.** This is a preview of a hypothetical v2.

Response (200), the recorded msdirect example:
```json
{"check_id": "CUAD_UNCAPPED_LIABILITY", "check_name": "Uncapped Liability", "polarity": "risk",
 "verdict": "worse", "label": "Rune scores this wording as riskier", "direction": "worse",
 "p_before": 0.1645, "p_after": 0.9526, "dp": 0.7881, "band_before": "mid", "band_after": "high",
 "thresholds": {"t_lo": 0.06, "t_hi": 0.881},
 "board_p": 0.0675, "deadband": 0.1616, "deadband_source": "eval/results/jitter.json",
 "side_effects": [], "side_effect_text": null, "mode": "amend", "section_id": "S004",
 "server_time_s": 0.111, "wall_time_s": 1.834, "cost_usd": 0.000445, "checks_scored": 18, "missing": [],
 "disclaimer": "Rune's preview score with this wording. Not legal advice, and not re-checked by GLM.", "cached": false,
 "recorded_replay": true, "badge": "RECORDED REPLAY", "product": "Counterline", "recorded_on": "2026-12-18",
 "sample_id": "msdirect", "attempts": 1, "attempts_all_runs": 4, "wanted": "worse",
 "note": "a recorded demo of one real run, not evidence; statistics: eval/results/fixloop_live.json"}
```
- **`verdict`**, judged polarity-aware against the shipped thresholds and the deadband:
  - `improved`: the band moved the right way by ≥ deadband
  - `borderline`: the band moved, either way, by less than the deadband
  - `no_change`: same band
  - `worse`: the band moved the wrong way by ≥ deadband
- **`label`**: show it verbatim. It already says where the score ended up, e.g. "Score fell (0.59 → 0.06) but is still in the review band" or "Rune partly sees this protection (review band)".
- **`direction`**: `better`, `worse` or `null`. It shows which way a borderline step went.
- **Show next to the label:** `p_before → p_after` and the band names. A big move inside one band is still `no_change`.
- **`thresholds`**: `{"t_lo": …, "t_hi": …}`, the band edges for the target check from `app/thresholds.json` — below `t_lo` is the below-threshold band, at or above `t_hi` is the high band, and between them is the review band. `null` when the check has no entry (no per-check entry and no default). The recorded previews carry the same field.
- **Scores:** `p_before` / `p_after` are the two fresh runs. `board_p` is the stored board score, for reference only.
- **Side effects:**
  - `side_effects`: other checks that moved to a worse band by ≥ deadband, as `[{id, name, polarity, p_before, p_after, band_before, band_after, dp}]`.
  - `side_effect_text`: e.g. "This wording may add risk: Uncapped Liability", or "…; may weaken protection: …". These can include Rune's run-to-run jitter.
- **Always show `disclaimer`.** Never say "fixed" or "safe".
- **Times:** `server_time_s` is the sum of both calls. `wall_time_s` is elapsed for the pair.
- `cached: true`: the same wording was already scored for this doc and check. No new call was made.
- **Recordings also carry** `attempts`, `attempts_all_runs`, `wanted` and `note`: recorded previews were chosen to show each outcome, and the statistics live in `BENCHMARK.md`.

**Errors:**
| Status | When |
|---|---|
| 400 | Empty or too long wording, or an info check |
| 404 | Unknown doc or check |
| 409 | Analysis not finished, or no stored wording and none sent |
| 422 | `wording` isn't a string |
| 502 | Rune failed. Retry |

Never a 500. In replay mode, custom wording always gets the envelope.

### `GET /api/redlines/{doc_id}?filename=…`
- Returns `.docx` bytes with `Content-Disposition: attachment; filename="Proposed Redlines.docx"`. `filename` is sanitised.
- The document is a standalone addendum:
  - one entry per check with stored counter-wording
  - the verified original in `<w:del>` (exact quotes only) and the counter-wording in `<w:ins>`
  - the rationale
  - a "cut short" warning when truncated
  - a "Rune preview: high band → below threshold, p 0.9968 → 0.0 (improved)." line, only when the stored wording's preview improved
- **Content type:** `.docx` when it succeeds, but **`application/json` (the live-only envelope) when it's 200 and nothing is recorded** — never download blindly. In the UI: `fetch()`, check `Content-Type` for the OOXML type before building a blob download, and otherwise show the envelope's `message`. Gate the button on the sample manifest's `redlines: true` in replay mode.
- Errors (live mode):
  - 404: unknown doc
  - 409: no counter-wording generated yet
- In replay, the recorded `.docx` starts with "RECORDED REPLAY: built by Counterline from a recorded sample run…".

### `GET /api/benchmark`
Serves `eval/results/test_summary.json` unmodified, plus two optional keys (review M5d #1):
- `"speed_final"`: the `summary` object of `eval/results/speed_final.json` — the board speed re-measured on the final code (`server_s_median` 0.0715, `wall_s_median` 0.425, `to_board_s_median` 0.426, plus p90s, cost, and a methodology `note`). Use this for the board-speed tile, not the M4-era `ops.rune` row.
- `"fixloop"`: the `summary` object of `eval/results/fixloop_live.json` — the verified-fix-loop evidence (`verdict_counts`, the 15-DeepSeek / 2-weak split in `verdict_counts_by_source`, side-effect counts and rate, timing medians, spend).
- Both are `null` when the file is missing.
- `test_summary.json` itself is generated by `eval/run.py`, never hand-edited.
- Top-level keys: `dataset`, `contracts_total`, `contracts_benchmarked`, `skipped_over_120k_chars`, `checks`, `thresholds_source`, `no_escalation_source`, `metrics_common_subset`, `metrics_all_errors_as_misses`, `ops` (speed and cost per arm), `calibration`, `long_contracts`, `jitter`, `escalation_val`, `spend_usd`, …
- Headline numbers and their wording are in `BENCHMARK.md`.
- 404 only if the benchmark was never generated. It ships in the repo.

## States, per screen

| State | How you know | What to show |
|---|---|---|
| **Loading (analysis)** | `analyze` returned, no `board` yet | The contract (from `meta.sections`) and an empty board |
| **Partial: board, no buckets** | `board` arrived, `confirm` not yet; rows with `verifying: true` | Scores only — bands arrive with `confirm`. "Verifying…" on the rows being checked. Hints may arrive first, to scroll to the clause |
| **Partial: hints failed** | `hints.error` | Nothing to fix: the quote's `true_section` arrives in `confirm` |
| **Partial: verification failed** | `system2_error`, then rows `ASK_A_LAWYER` / `verification_failed` | "Couldn't verify, ask a lawyer" on those rows; scores still shown |
| **Partial: numbers** | `numbers.status` ≠ `ok`, or fields `dropped` / `absent`, or what-ifs `available: false` | The `missing` inputs by name; never a guessed number |
| **Done** | `done` | Timings (server and wall), cost, `errors` if any |
| **Error** | `error` event, or an HTTP 4xx with `detail` | The sentence in `message` / `detail`, and a retry |
| **Negotiate loading** | `meta` arrived, `delta`s streaming | The text as it streams |
| **Negotiate done / cut short** | `done`, `truncated` | Three parts; a warning when truncated |
| **Preview loading** | request in flight (wall time ~1–2 s) | The current wording, waiting |
| **Preview result** | 200 with `verdict` | Label, p before → after with bands, side effects, disclaimer |
| **Replay** | `/health.live` false, or `meta.replay`, `recorded_replay: true` | The RECORDED REPLAY badge on everything replayed |
| **Replay: not recorded** | `available: false, live_only: true` (JSON) or a `live_only` event (SSE) | `message`, plus how to run live locally |
