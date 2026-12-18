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
import re
from functools import lru_cache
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


# ---------------------------------------------------------------- sample descriptions (M5d.1)

_ROLE_ALIASES = {"licensor", "licensee", "client", "provider", "party", "parties", "company",
                 "supplier", "vendor", "purchaser", "buyer", "seller", "consultant", "customer",
                 "employer", "contractor"}
# "This Sponsorship Agreement ("Agreement")" is the reliable form; the all-caps
# "\bWORDS+ AGREEMENT\b" form is only a fallback (a confidentiality header like
# "REDRACTED PROVISIONS OF THIS AGREEMENT" also matches it)
_TYPE_THIS = re.compile(r"\bThis\s+([A-Za-z][a-zA-Z]+(?:\s+[A-Za-z]+){0,3}?)\s+Agreement\b", re.I)
_TYPE_CAPS = re.compile(r"\b([A-Z][A-Z-]*(?:\s+[A-Z][A-Z-]*){0,2})\s+AGREEMENT\b")
_LEGAL_SUFFIX = re.compile(r",?\s+(?:Inc\.?|Ltd\.?|LLC|L\.L\.C\.?|Co\.?|Corp\.?|Corporation|"
                           r"Company|Private\s+Limited|Pvt\.?\s+Ltd\.?|plc|LP|L\.P\.)$", re.I)


def _party_name(raw: str) -> str | None:
    """A display name for one party phrase: its leading name (legal suffix dropped),
    shortened to the quoted alias when the full name is long and the alias is a name,
    not a role word like "Licensor"."""
    # the leading name, up to a comma / parenthesis / quote / sentence-ending period
    m = re.match(r"\s*([A-Z][\w.&'/ -]{2,60}?)(?=\s*[,(\"\n]|\.\s|$)", raw + "\n")
    full = (m.group(1) if m else raw.split(",")[0]).strip().rstrip(".")
    # a long name shortens to its quoted alias when that's a name, not a role word
    alias = re.search(r'\("([^"]+)"\)', raw)
    if alias:
        short = alias.group(1).strip()
        if short and short.lower() not in _ROLE_ALIASES and len(short) < len(full) and len(full) > 25:
            return short
    return _LEGAL_SUFFIX.sub("", full).strip() or None


def _split_parties(window: str) -> tuple[str, str] | None:
    """Split the two parties on the first standalone 'and' outside quotes, parentheses
    and brackets (descriptions inside them often contain 'and')."""
    depth, in_q, i, n = 0, False, 0, len(window)
    while i < n:
        ch = window[i]
        if ch == '"':
            in_q = not in_q
        elif not in_q:
            if ch in "([":
                depth += 1
            elif ch in ")]":
                depth = max(0, depth - 1)
            elif (depth == 0 and window[i:i + 3] == "and"
                  and not window[i - 1:i].isalnum() and not window[i + 3:i + 4].isalnum()):
                return window[:i].strip(" ,;:"), window[i + 3:].strip(" ,;:")
        i += 1
    return None


def describe(text: str) -> dict:
    """{display_title, blurb} derived from the contract's OWN text: the agreement type and
    the two parties — never the CUAD file name. Empty dict when either can't be found
    (the caller falls back to the file title)."""
    head = text[:4000]
    tm = _TYPE_THIS.search(head) or _TYPE_CAPS.search(head)
    if tm is None:
        return {}
    kind = tm.group(1).strip().lower() + " agreement"
    bm = re.search(r"(?:by\s+and\s+)?between[:\s]+(.{80,900})", head, re.S)
    if bm is None:
        return {}
    parts = _split_parties(bm.group(1))
    if parts is None:
        return {}
    a, b = _party_name(parts[0]), _party_name(parts[1])
    if not a or not b:
        return {}
    return {"display_title": f"{a} {kind}",
            "blurb": f"{kind[0].upper() + kind[1:]} between {a} and {b}."}
