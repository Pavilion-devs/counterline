"""Recorded replays (M5d): what a judge with no key can exercise, and how it's served.

Everything here was recorded from real runs of this code by `eval/record_replays.py`
and is served unmodified. Every recorded payload carries the RECORDED REPLAY badge
in its own data:

  samples/replays/<sample>.jsonl     analysis stream (meta -> board -> hints -> confirm -> numbers -> done);
                                     meta.replay = {badge, product, sample_id, recorded_on}
  samples/replays/<v2 id>.jsonl      a v1 -> v2 stream (meta -> text_diff -> board -> ... -> diff -> numbers -> done)
  samples/replays/negotiate.json     {"<sample>/<check>": {"events": [...SSE events...], "badge", ...}}
  samples/replays/previews.json      {"<sample>/<check>": {...POST /api/preview result..., "badge", ...}}
  samples/replays/redlines/<sample>.docx   the addendum built from the recorded advice
  samples/replays/manifest.json      what is recorded per sample (also merged into GET /api/samples)

IDs are allowlisted (samples/contracts.json + its v2 list); a path never leaves
samples/replays/.
"""
from __future__ import annotations

import json
from pathlib import Path

from .config import PRODUCT_NAME

ROOT = Path(__file__).resolve().parent.parent
SAMPLES_DIR = ROOT / "samples"
REPLAYS_DIR = SAMPLES_DIR / "replays"
BADGE = "RECORDED REPLAY"

NOT_RECORDED = "Live mode, local with your key: this isn't in the recorded replay."
ANALYZE_LIVE_ONLY = ("Analysing your own contract needs live mode: run it locally with your FIREWORKS_API_KEY. "
                     "The recorded samples work without a key.")


def badge() -> dict:
    return {"recorded_replay": True, "badge": BADGE, "product": PRODUCT_NAME}


def _json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def contracts() -> dict:
    return _json(SAMPLES_DIR / "contracts.json") or {"samples": [], "v2": []}


def sample_ids() -> set[str]:
    return {s["id"] for s in contracts().get("samples", [])}


def v2_ids() -> dict[str, str]:
    """{v2 id: base sample id}."""
    return {v["id"]: v["base"] for v in contracts().get("v2", [])}


def replay_ids() -> set[str]:
    return sample_ids() | set(v2_ids())


def stream_path(replay_id: str, replays_dir: Path | None = None) -> Path | None:
    """Allowlisted ids only, and the path must stay inside the replays dir."""
    base = (replays_dir or REPLAYS_DIR).resolve()
    if replay_id not in replay_ids():
        return None
    path = (base / f"{replay_id}.jsonl").resolve()
    if path.parent != base or not path.exists():
        return None
    return path


def manifest() -> dict:
    return _json(REPLAYS_DIR / "manifest.json") or {}


def negotiate_events(sample_id: str, check_id: str) -> list[dict] | None:
    data = _json(REPLAYS_DIR / "negotiate.json")
    rec = data.get(f"{sample_id}/{check_id}") if isinstance(data, dict) else None
    if not isinstance(rec, dict) or not isinstance(rec.get("events"), list):
        return None
    return rec["events"]


def redlines_path(sample_id: str) -> Path | None:
    if sample_id not in sample_ids():
        return None
    base = (REPLAYS_DIR / "redlines").resolve()
    path = (base / f"{sample_id}.docx").resolve()
    return path if path.parent == base and path.exists() else None
