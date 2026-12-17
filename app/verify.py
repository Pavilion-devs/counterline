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

    # 1) cited section first
    if cited_section and cited_section in by_sid:
        hit = _find_in(nq, by_sid[cited_section])
        if hit == "exact":
            return QuoteCheck(VERIFIED, cited_section, cited_section)
        if hit == "fuzzy":
            return QuoteCheck(APPROX, cited_section, cited_section, approx=True)

    # 2) whole contract (exact, then fuzzy)
    whole = _whole_text(sections)
    if _find_in(nq, whole) == "exact":
        # locate the true section(s)
        true_sid = _locate_sections(nq, sec_norms, whole)
        if cited_section and true_sid and cited_section not in true_sid:
            s = true_sid[0] if len(true_sid) == 1 else true_sid[0]
            return QuoteCheck(CORRECTED, s, cited_section)
        return QuoteCheck(VERIFIED, true_sid[0] if true_sid else cited_section, cited_section)
    if _find_in(nq, whole) == "fuzzy":
        true_sid = _locate_sections(nq, sec_norms, whole, fuzzy=True)
        if cited_section and true_sid and cited_section not in true_sid:
            return QuoteCheck(CORRECTED, true_sid[0], cited_section, approx=True)
        return QuoteCheck(APPROX, true_sid[0] if true_sid else cited_section, cited_section, approx=True)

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
