"""Record the replays (M5d): every engine feature a judge with no key can exercise.

Runs the REAL code through the HTTP API (FastAPI TestClient, live key) and saves what
it returned, unmodified except for a `replay` / badge block added to each payload so
the data itself says RECORDED REPLAY:

  samples/replays/<sample>.jsonl      analyze -> stream (board, hints, confirm, numbers, done)
  samples/replays/tickets_v2.jsonl    the v1 -> v2 stream (text_diff, diff, changed_vs_v1)
  samples/replays/negotiate.json      DeepSeek counter-wording SSE events, one per TARGET
  samples/replays/previews.json       POST /api/preview of that stored wording
  samples/replays/redlines/<s>.docx   the addendum built from the recorded advice
  samples/replays/manifest.json       what's recorded, when, and the spend

The three previews are chosen to show the three honest outcomes (improved, no change,
and the msdirect "worse" case). Each target is tried up to MAX_ATTEMPTS times
(new counter-wording each time) until its preview shows the wanted verdict; the
attempt count is saved. They are DEMOS of real runs, not evidence: the fix-loop
statistics come only from eval/results/fixloop_live.json.

    .venv/bin/python -m eval.record_replays                 # everything
    .venv/bin/python -m eval.record_replays --only msdirect # one sample (stream + its target), merged in
If any event schema changes later, re-run this (everything).
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
REPLAYS = ROOT / "samples" / "replays"
SAMPLES = ["tickets", "operaltd", "msdirect"]
V2 = {"tickets_v2": "tickets"}
# (sample, check, wanted verdict) + fallbacks if the check isn't eligible on the new board
TARGETS = [
    ("tickets", ["CUAD_UNCAPPED_LIABILITY", "CUAD_NOTICE_PERIOD_TO_TERMINATE_RENEWAL"], "no_change"),
    ("operaltd", ["FRN_PAYMENT_TERMS", "FRN_INDEMNIFICATION", "FRN_KILL_FEE"], "improved"),
    ("msdirect", ["CUAD_UNCAPPED_LIABILITY"], "worse"),
]
MAX_ATTEMPTS = {"worse": 8}          # per wanted verdict; default 3. "worse" is rare (1 of 15 in the evidence)


def events(text: str) -> list[dict]:
    out, ev = [], None
    for line in text.splitlines():
        if line.startswith("event: "):
            ev = line[7:]
        elif line.startswith("data: ") and ev:
            out.append({"event": ev, "data": json.loads(line[6:])})
            ev = None
    return out


def first(evs: list[dict], name: str) -> dict | None:
    return next((e["data"] for e in evs if e["event"] == name), None)


def main() -> int:
    from app import config, main as app_main, negotiate, redline, replay
    from app.store import STORE
    if not config.has_live_key():
        print("no live key configured", file=sys.stderr)
        return 2
    only = sys.argv[sys.argv.index("--only") + 1] if "--only" in sys.argv else None
    samples = [only] if only else SAMPLES
    v2s = {k: v for k, v in V2.items() if not only or v == only}
    targets = [t for t in TARGETS if not only or t[0] == only]
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    stamp = {**replay.badge(), "recorded_on": today}
    c = TestClient(app_main.app)
    spend = 0.0
    doc_ids: dict[str, str] = {}
    boards: dict[str, dict] = {}

    def record_stream(rid: str, text: str, prev: str | None = None) -> list[dict]:
        nonlocal spend
        data = {"text": text} | ({"prev_doc_id": doc_ids[prev]} if prev else {})
        r = c.post("/api/analyze", data=data)
        r.raise_for_status()
        did = r.json()["doc_id"]
        STORE.get(did)["sample"] = rid               # meta.sample says which sample this is
        evs = events(c.get(f"/api/stream/{did}").text)
        names = [e["event"] for e in evs]
        if "error" in names or names[-1] != "done":
            raise SystemExit(f"{rid}: stream failed: {names}")
        evs[0]["data"]["replay"] = {**stamp, "sample_id": rid, "v1": prev}
        (REPLAYS / f"{rid}.jsonl").write_text("".join(json.dumps(e) + "\n" for e in evs))
        done = first(evs, "done")
        spend += done["cost_usd"]
        doc_ids[rid] = did
        print(f"{rid}: {names} server {done['timings']['total_server_s']} s wall {done['timings']['total_wall_s']} s "
              f"${done['cost_usd']}", flush=True)
        return evs

    for s in samples:
        evs = record_stream(s, (ROOT / "samples" / f"{s}.txt").read_text())
        boards[s] = first(evs, "confirm")["rows"]
    for v2, base in v2s.items():
        record_stream(v2, (ROOT / "samples" / f"{v2}.txt").read_text(), prev=base)

    def load(name):
        try:
            data = json.loads((REPLAYS / name).read_text()) if only else {}
        except (OSError, ValueError):
            data = {}
        return {k: v for k, v in data.items() if not k.startswith(f"{only}/")} if only else {}
    negotiate_rec, preview_rec = load("negotiate.json"), load("previews.json")
    old_previews = (json.loads((REPLAYS / "previews.json").read_text())
                    if only and (REPLAYS / "previews.json").exists() else {})
    winning_entries: dict[str, list] = {}
    old_manifest = json.loads((REPLAYS / "manifest.json").read_text()) if only else {}
    results = [t for t in old_manifest.get("targets", []) if t.get("sample") != only]
    for sample, checks, want in targets:
        cid = next((x for x in checks if negotiate.eligible(boards[sample].get(x))), None)
        if cid is None:
            print(f"{sample}: none of {checks} eligible on this board — skipped", flush=True)
            results.append({"sample": sample, "wanted": want, "skipped": "not_eligible"})
            continue
        did = doc_ids[sample]
        got = None
        for attempt in range(1, MAX_ATTEMPTS.get(want, 3) + 1):
            nevs = events(c.get(f"/api/negotiate/{did}/{cid}").text)
            ndone = first(nevs, "done")
            if ndone is None:
                print(f"{sample}/{cid}: negotiate failed {first(nevs, 'error')}", flush=True)
                continue
            spend += ndone["cost_usd"]
            r = c.post(f"/api/preview/{did}/{cid}")
            if r.status_code != 200:
                print(f"{sample}/{cid}: preview {r.status_code} {r.text[:200]}", flush=True)
                continue
            pv = r.json()
            spend += pv["cost_usd"]
            # snapshot NOW: a later attempt overwrites STORE's advice, and the .docx must
            # carry the wording that actually won (review M5d #6)
            from app import redline as _redline
            got = (attempt, nevs, pv, _redline.entries_from_doc(STORE.get(did)))
            print(f"{sample}/{cid} attempt {attempt}: {pv['verdict']} {pv['p_before']} -> {pv['p_after']} "
                  f"({pv['label']})", flush=True)
            if pv["verdict"] == want:
                break
        if got is None:
            results.append({"sample": sample, "check": cid, "wanted": want, "skipped": "failed"})
            continue
        attempt, nevs, pv, win_entries = got
        nevs[0]["data"].update({**stamp, "sample_id": sample})
        key = f"{sample}/{cid}"
        negotiate_rec[key] = {**stamp, "sample_id": sample, "check_id": cid, "events": nevs}
        # attempts_all_runs: total attempts across every recording run kept for this target
        # (a re-record can replace a run whose attempts are worth remembering, review M5d #7)
        old = old_previews.get(key) or {}
        all_runs = (old.get("attempts_all_runs") or old.get("attempts") or 0) + attempt if old else attempt
        preview_rec[key] = {**pv, **stamp, "sample_id": sample, "attempts": attempt, "wanted": want,
                            **({"attempts_all_runs": all_runs} if all_runs > attempt else {}),
                            "note": "a recorded demo of one real run, not evidence; statistics: "
                                    "eval/results/fixloop_live.json"}
        results.append({"sample": sample, "check": cid, "wanted": want, "verdict": pv["verdict"],
                        "attempts": attempt, **({"attempts_all_runs": all_runs} if all_runs > attempt else {})})
        winning_entries[sample] = win_entries

    (REPLAYS / "negotiate.json").write_text(json.dumps(negotiate_rec, indent=1) + "\n")
    (REPLAYS / "previews.json").write_text(json.dumps(preview_rec, indent=1) + "\n")

    (REPLAYS / "redlines").mkdir(exist_ok=True)
    manifest = {**stamp, "samples": dict(old_manifest.get("samples") or {}),
                "v2": {k: {"base": v} for k, v in V2.items()}, "targets": results}
    for s in samples:
        entries = winning_entries.get(s) or redline.entries_from_doc(STORE.get(doc_ids[s]))
        has_docx = bool(entries)
        if has_docx:
            note = (f"{replay.BADGE}: built by {config.PRODUCT_NAME} from a recorded sample run "
                    f"({today}); the wording below is the recorded AI draft.")
            (REPLAYS / "redlines" / f"{s}.docx").write_bytes(redline.build_docx(entries, note=note))
        manifest["samples"][s] = {
            "stream": True,
            "v2": next((k for k, v in V2.items() if v == s), None),
            "advice": sorted(k.split("/")[1] for k in negotiate_rec if k.startswith(s + "/")),
            "previews": sorted(k.split("/")[1] for k in preview_rec if k.startswith(s + "/")),
            "redlines": has_docx,
        }
    manifest["spend_usd"] = round(spend + (old_manifest.get("spend_usd") or 0), 6)   # all recording runs kept
    if only and old_manifest.get("spend_note"):
        manifest["spend_note"] = old_manifest["spend_note"]     # kept across merges (review M5d #7)
    (REPLAYS / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")
    print(json.dumps(manifest, indent=1))
    return 0


if __name__ == "__main__":
    t0 = time.monotonic()
    rc = main()
    print(f"elapsed {time.monotonic() - t0:.1f} s")
    sys.exit(rc)
