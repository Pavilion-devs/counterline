"""Quote verification: every quote GLM returns is checked against the document
text in code: search the cited section first, then the whole
contract; a quote found elsewhere (or spanning sections) shows the TRUE section
with a "corrected" badge; fuzzy match only at >= 0.95 similarity ("approx").

Performance (E0, review #3): exact substring is checked once per haystack; the
fuzzy search only inspects windows around verbatim "anchor" chunks of the quote
(pigeonhole: a >= 0.95 match leaves at most ~5% of the quote edited, so at least
one of e+1 disjoint chunks must appear verbatim), and runs quick_ratio() before
ratio(). An unfound quote on a 120K-character contract costs milliseconds.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher

FUZZY_THRESHOLD = 0.95
MIN_QUOTE_CHARS = 8          # shorter than this is not a meaningful verbatim quote
MIN_FUZZY_CHARS = 20         # below this, 0.95 similarity means exact anyway
MAX_ANCHOR_HITS = 40         # per anchor chunk, bounds the work on repetitive text

# statuses shown in the UI (badges): ✓ verified / ≈ approx / ↪ corrected / ✗ not found
VERIFIED = "verified"
APPROX = "approx"
CORRECTED = "corrected"
NOT_FOUND = "not_found"

_REPLACEMENTS = {"‘": "'", "’": "'", "“": '"', "”": '"',
                 "«": '"', "»": '"', "–": "-", "—": "-", "−": "-"}


@dataclass
class QuoteCheck:
    status: str                 # verified | approx | corrected | not_found
    true_section: str | None    # section that actually contains the quote
    cited_section: str | None
    approx: bool = False
    start: int | None = None    # offset of the quote in the TRUE section's original text
    end: int | None = None      # (exclusive); only set when the span maps safely

    @property
    def found(self) -> bool:
        return self.status in (VERIFIED, APPROX, CORRECTED)


def normalize(text: str) -> str:
    """NFKC, straight quotes/dashes, collapsed whitespace; case kept (quotes are verbatim)."""
    if not text:
        return ""
    t = unicodedata.normalize("NFKC", text)
    for k, v in _REPLACEMENTS.items():
        t = t.replace(k, v)
    return re.sub(r"\s+", " ", t).strip()


# ---------------------------------------------------------------- offsets

def _nfkc_map(text: str) -> tuple[str, list[int]] | None:
    """NFKC-normalised text plus a map (normalised index -> original index).

    Char-wise expansion, so ligatures like "ﬁ" -> "fi" map both chars to the
    ligature's index. Returns None if NFKC recomposes across characters (the
    char-wise result differs from whole-string NFKC); callers then skip the
    highlight rather than mark the wrong span (review #4).
    """
    parts: list[str] = []
    mapping: list[int] = []
    for ti, ch in enumerate(text):
        n = unicodedata.normalize("NFKC", ch)
        parts.append(n)
        mapping.extend([ti] * len(n))
    src = "".join(parts)
    if src != unicodedata.normalize("NFKC", text):
        return None
    return src, mapping


def _norm_with_map(text: str) -> tuple[str, list[int]] | None:
    """Same output as normalize(text), plus a map (norm index -> original index)."""
    m = _nfkc_map(text)
    if m is None:
        return None
    src, base = m
    out: list[str] = []
    idx: list[int] = []
    prev_space = True  # leading whitespace dropped
    for j, ch in enumerate(src):
        ch = _REPLACEMENTS.get(ch, ch)
        if ch.isspace():
            if not prev_space:
                out.append(" ")
                idx.append(base[j])
            prev_space = True
        else:
            out.append(ch)
            idx.append(base[j])
            prev_space = False
    if out and out[-1] == " ":
        out.pop()
        idx.pop()
    return "".join(out), idx


def _offsets_in_section(nq: str, original: str) -> tuple[int, int] | None:
    """(start, end) of the normalised quote in the ORIGINAL section text, or None."""
    m = _norm_with_map(original)
    if m is None:
        return None
    norm, idx = m
    pos = norm.find(nq)
    if pos < 0:
        return None
    return idx[pos], idx[pos + len(nq) - 1] + 1


# ---------------------------------------------------------------- fuzzy search

def _anchors(needle: str) -> list[tuple[int, str]]:
    """Disjoint chunks of the needle; at least one must occur verbatim in any
    window whose similarity to the needle is >= FUZZY_THRESHOLD."""
    max_edits = int(len(needle) * (1 - FUZZY_THRESHOLD)) + 1
    k = max_edits + 1
    size = len(needle) // k
    if size < 4:
        return []
    return [(i * size, needle[i * size:(i + 1) * size]) for i in range(k)]


def _fuzzy_best(needle: str, hay: str) -> tuple[float, int] | None:
    """Best (ratio, window_start) >= FUZZY_THRESHOLD, or None. Anchor-filtered."""
    L = len(needle)
    if L < MIN_FUZZY_CHARS or not hay:
        return None
    slack = int(L * (1 - FUZZY_THRESHOLD)) + 1
    starts: set[int] = set()
    for off, chunk in _anchors(needle):
        pos = hay.find(chunk)
        hits = 0
        while pos >= 0 and hits < MAX_ANCHOR_HITS:
            base = pos - off
            for s in range(base - slack, base + slack + 1):
                if 0 <= s <= max(0, len(hay) - 1):
                    starts.add(s)
            hits += 1
            pos = hay.find(chunk, pos + 1)
    best: tuple[float, int] | None = None
    for s in sorted(starts):
        sm = SequenceMatcher(None, needle, hay[s:s + L], autojunk=False)
        if sm.quick_ratio() < FUZZY_THRESHOLD:
            continue
        r = sm.ratio()
        if r >= FUZZY_THRESHOLD and (best is None or r > best[0]):
            best = (r, s)
    return best


# ---------------------------------------------------------------- main entry

def check_quote(quote: str | None, cited_section: str | None,
                sections: list[tuple]) -> QuoteCheck:
    """Verify one quote against the document. Never raises."""
    if not quote or not str(quote).strip():
        return QuoteCheck(NOT_FOUND, None, cited_section)
    nq = normalize(str(quote)).strip('"').strip("'").strip()  # GLM's wrapping quote marks
    if len(nq) < MIN_QUOTE_CHARS:
        return QuoteCheck(NOT_FOUND, None, cited_section)

    norms = [(s[0], normalize(s[3]), s[3]) for s in sections]
    by_sid = {sid: (n, o) for sid, n, o in norms}

    def _span(sid: str) -> tuple[int | None, int | None]:
        off = _offsets_in_section(nq, by_sid[sid][1])
        return (off[0], off[1]) if off else (None, None)

    # 1) cited section first
    if cited_section in by_sid:
        n_cited = by_sid[cited_section][0]
        if nq in n_cited:
            st, en = _span(cited_section)
            return QuoteCheck(VERIFIED, cited_section, cited_section, start=st, end=en)

    # 2) exact anywhere: a single section, or spanning a boundary
    exact_secs = [sid for sid, n, _ in norms if nq in n]
    if exact_secs:
        sid = exact_secs[0]
        st, en = _span(sid)
        status = CORRECTED if cited_section and cited_section != sid else VERIFIED
        return QuoteCheck(status, sid, cited_section, start=st, end=en)
    whole = " ".join(n for _, n, _ in norms)
    if nq in whole:
        sid = _section_at(whole.find(nq), norms)
        status = CORRECTED if cited_section and cited_section != sid else VERIFIED
        return QuoteCheck(status, sid, cited_section)

    # 3) fuzzy (>= 0.95): cited section first, then the whole contract.
    # A fuzzy hit is ALWAYS "approx", even in another section (review M5b #1):
    # VERIFIED and CORRECTED mean an exact match, so a paraphrase or typo is
    # never corrected into, or struck through as, the contract's own words.
    if cited_section in by_sid and _fuzzy_best(nq, by_sid[cited_section][0]):
        return QuoteCheck(APPROX, cited_section, cited_section, approx=True)
    hit = _fuzzy_best(nq, whole)
    if hit:
        sid = _section_at(hit[1], norms)
        return QuoteCheck(APPROX, sid, cited_section, approx=True)

    return QuoteCheck(NOT_FOUND, None, cited_section)


def _section_at(pos: int, norms: list[tuple[str, str, str]]) -> str | None:
    """Section id containing character `pos` of " ".join(normalised sections)."""
    acc = 0
    for sid, n, _ in norms:
        if pos < acc + len(n) + 1:
            return sid
        acc += len(n) + 1
    return norms[-1][0] if norms else None
