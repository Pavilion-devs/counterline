"""Quote verification: every quote GLM returns is checked against the document
text in code: search the cited section first, then the
whole contract; a quote found elsewhere (or spanning sections) shows the TRUE
section with a "corrected" badge; fuzzy match only at >= 0.95 similarity.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher

from .ingest import sectionize  # noqa: F401  (kept for API parity)

FUZZY_THRESHOLD = 0.95

# statuses shown in the UI (badges): ✓ verified / ≈ approx / ↪ corrected / ✗ not found
VERIFIED = "verified"
APPROX = "approx"
CORRECTED = "corrected"
NOT_FOUND = "not_found"


@dataclass
class QuoteCheck:
    status: str                 # verified | approx | corrected | not_found
    true_section: str | None    # section that actually contains the quote
    cited_section: str | None
    approx: bool = False
    start: int | None = None    # offset of the quote in the TRUE section's original text
    end: int | None = None      # (exclusive); only set for exact/corrected matches

    @property
    def found(self) -> bool:
        return self.status in (VERIFIED, APPROX, CORRECTED)


def normalize(text: str) -> str:
    """Normalize whitespace and quote marks; keep case (quotes are verbatim)."""
    if not text:
        return ""
    t = unicodedata.normalize("NFKC", text)
    # curly/single/guillemet quotes and dashes -> plain
    replacements = {"‘": "'", "’": "'", "“": '"', "”": '"',
                    "«": '"', "»": '"', "–": "-", "—": "-", "−": "-"}
    for k, v in replacements.items():
        t = t.replace(k, v)
    t = re.sub(r"\s+", " ", t)
    return t.strip()


def _section_norms(sections: list[tuple]) -> list[tuple[str, str, str]]:
    """[(sid, normalized_section, original_text)]"""
    return [(sid, normalize(txt), txt) for sid, _, _, txt in sections]


def _whole_text(sections: list[tuple]) -> str:
    return normalize("\n".join(txt for _, _, _, txt in sections))


def _norm_with_map(text: str) -> tuple[str, list[int]]:
    """Normalize like normalize() but keep a map: norm_index -> original_index."""
    # NFKC can change length; do char-wise with index tracking
    src = unicodedata.normalize("NFKC", text)
    base = [i for i in range(len(text))] if len(src) == len(text) else _char_map(text, src)
    out: list[str] = []
    idx: list[int] = []
    replacements = {"‘": "'", "’": "'", "“": '"', "”": '"',
                    "«": '"', "»": '"', "–": "-", "—": "-", "−": "-"}
    prev_space = True
    for j, ch in enumerate(src):
        orig = base[j]
        if ch in replacements:
            ch = replacements[ch]
        if ch.isspace():
            if not prev_space:
                out.append(" ")
                idx.append(orig)
            prev_space = True
        else:
            out.append(ch)
            idx.append(orig)
            prev_space = False
    # strip ends
    s = "".join(out).strip()
    if not s:
        return "", []
    lead = len(out) - len("".join(out).lstrip())
    return s, idx[lead:lead + len(s)]


def _char_map(text: str, src: str) -> list[int]:
    """Index map text->src when NFKC changed lengths: map each src char to the
    text index of the char it came from (best effort, monotone)."""
    mapping: list[int] = []
    ti = 0
    for si in range(len(src)):
        while ti < len(text) and unicodedata.normalize("NFKC", text[ti]) != src[si]:
            ti += 1
        if ti >= len(text):
            mapping.append(len(text) - 1)
        else:
            mapping.append(ti)
            ti += 1
    return mapping


def _offsets_in_section(nq: str, original: str) -> tuple[int, int] | None:
    """(start, end) of the normalized quote in the ORIGINAL section text, or None."""
    norm, idx = _norm_with_map(original)
    pos = norm.find(nq)
    if pos < 0:
        return None
    start = idx[pos]
    end = idx[pos + len(nq) - 1] + 1
    return start, end


def check_quote(quote: str | None, cited_section: str | None,
                sections: list[tuple]) -> QuoteCheck:
    """Verify one quote against the document. Never raises."""
    if not quote or not quote.strip():
        return QuoteCheck(NOT_FOUND, None, cited_section)
    nq = normalize(quote)
    # wrapping quote marks are delimiters GLM adds, not content
    nq = nq.strip('"').strip("'").strip()
    if len(nq) < 8:  # too short to be a meaningful verbatim quote
        return QuoteCheck(NOT_FOUND, None, cited_section)
    sec_norms = _section_norms(sections)
    by_sid = {sid: n for sid, n, _ in sec_norms}
    originals = {sid: o for sid, _, o in [(s[0], None, s[3]) for s in sections]}

    # 1) cited section first
    if cited_section and cited_section in by_sid:
        hit = _find_in(nq, by_sid[cited_section])
        if hit == "exact":
            off = _offsets_in_section(nq, originals[cited_section])
            return QuoteCheck(VERIFIED, cited_section, cited_section, start=off[0] if off else None, end=off[1] if off else None)
        if hit == "fuzzy":
            return QuoteCheck(APPROX, cited_section, cited_section, approx=True)

    # 2) whole contract (exact, then fuzzy)
    whole = _whole_text(sections)
    if _find_in(nq, whole) == "exact":
        # locate the true section(s)
        true_sid = _locate_sections(nq, sec_norms, whole)
        s = true_sid[0] if true_sid else cited_section
        off = _offsets_in_section(nq, originals[s]) if s in originals else None
        if cited_section and true_sid and cited_section not in true_sid:
            return QuoteCheck(CORRECTED, s, cited_section, start=off[0] if off else None, end=off[1] if off else None)
        return QuoteCheck(VERIFIED, s, cited_section, start=off[0] if off else None, end=off[1] if off else None)
    if _find_in(nq, whole) == "fuzzy":
        true_sid = _locate_sections(nq, sec_norms, whole, fuzzy=True)
        s = true_sid[0] if true_sid else cited_section
        if cited_section and true_sid and cited_section not in true_sid:
            return QuoteCheck(CORRECTED, s, cited_section, approx=True)
        return QuoteCheck(APPROX, s, cited_section, approx=True)

    return QuoteCheck(NOT_FOUND, None, cited_section)


def _find_in(needle: str, hay: str) -> str | None:
    if not needle or not hay:
        return None
    if needle in hay:
        return "exact"
    # fuzzy: best window in hay vs needle
    if len(needle) <= len(hay):
        best = max(
            SequenceMatcher(None, needle, hay[i:i + len(needle)]).ratio()
            for i in range(0, len(hay) - len(needle) + 1, max(1, len(needle) // 8))
        )
    else:
        best = SequenceMatcher(None, needle, hay).ratio()
    return "fuzzy" if best >= FUZZY_THRESHOLD else None


def _locate_sections(nq: str, sec_norms, whole: str, fuzzy: bool = False) -> list[str]:
    """Section(s) containing the normalized quote (fuzzy locate only if exact fails)."""
    exact_hits = [sid for sid, n, _ in sec_norms if nq in n]
    if exact_hits:
        return exact_hits
    if fuzzy:
        near = [sid for sid, n, _ in sec_norms if _find_in(nq, n) == "fuzzy"]
        if near:
            return near
    # spans a boundary: find the section with the longest overlap of the quote's first 30 chars
    head = nq[:30]
    cands = [(sid, n.find(head[:10])) for sid, n, _ in sec_norms]
    hits = [sid for sid, pos in cands if pos >= 0]
    return hits or []
