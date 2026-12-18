"""Re-run quote verification over the stored raw benchmark results (M5b.1, $0 API).

M5b.1 fixed verify.py: a fuzzy (>= 0.95) match found in a DIFFERENT section than the
one cited is now `approx`, never `corrected` — only exact matches are `corrected`.
The stored `quote_status` / `true_section` in eval/results/test_raw.jsonl and
test_band_patch.jsonl were computed before that fix, so this script recomputes them
from the stored quote + cited section + contract text (no model calls), then
re-summarises (eval.run.summarize) and regenerates BENCHMARK.md (eval.report).

    .venv/bin/python -m eval.reverify
"""
from __future__ import annotations

import json
import sys

from app.verify import check_quote

from .cuad import RESULTS, TEST_FILE, load

RAW = RESULTS / "test_raw.jsonl"
PATCH = RESULTS / "test_band_patch.jsonl"


def _recheck(rec: dict, sections: list) -> bool:
    """Update rec['quote_status'] / ['true_section'] in place. True if status changed."""
    if rec.get("quote_status") is None or not rec.get("quote"):
        return False
    old = rec["quote_status"]
    qc = check_quote(rec["quote"], rec.get("cited_section"), sections)
    rec["quote_status"], rec["true_section"] = qc.status, qc.true_section
    return qc.status != old


def main() -> int:
    docs, skipped = load(TEST_FILE)          # same subset as eval.run (<= 120K chars)
    secs = {d["title"]: d["sections"] for d in docs}
    changes: list[str] = []

    raw_rows = [json.loads(l) for l in RAW.read_text().splitlines() if l.strip()]
    for r in raw_rows:
        if r.get("exception") or r["arm"] == "rune" or r["title"] not in secs:
            continue
        for cid, c in (r.get("checks") or {}).items():
            old = c.get("quote_status")
            if _recheck(c, secs[r["title"]]):
                changes.append(f"{r['arm']:9} {r['title'][:40]:40} {cid}: {old} -> {c['quote_status']}")
    RAW.write_text("".join(json.dumps(r) + "\n" for r in raw_rows))

    if PATCH.exists():
        patch_rows = [json.loads(l) for l in PATCH.read_text().splitlines() if l.strip()]
        for pr in patch_rows:
            if pr["title"] in secs:
                old = pr.get("quote_status")
                if _recheck(pr, secs[pr["title"]]):
                    changes.append(f"{'patch':9} {pr['title'][:40]:40} {pr['check']}: {old} -> {pr['quote_status']}")
        PATCH.write_text("".join(json.dumps(r) + "\n" for r in patch_rows))

    print(f"re-verified {len(raw_rows)} raw rows + patch; {len(changes)} status change(s):")
    for line in changes:
        print("  " + line)

    # re-summarise from the updated raw files, then regenerate BENCHMARK.md
    from . import report, run
    run.summarize(docs, skipped)
    report.OUT.write_text(report.build())
    print(f"wrote {report.OUT.name} and {run.SUMMARY.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
