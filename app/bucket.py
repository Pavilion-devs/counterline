"""Bucket assignment per the §5.3 truth table. Buckets:
NOT_FLAGGED · CONFIRMED (optionally "escalated") · ASK_A_LAWYER (with a reason).

For `protective` checks the UI reads the same buckets the other way round:
CONFIRMED means the protection was FOUND. The buckets themselves are identical.
"""
from __future__ import annotations

from .checks import Check

NOT_FLAGGED = "NOT_FLAGGED"
CONFIRMED = "CONFIRMED"
ASK_A_LAWYER = "ASK_A_LAWYER"

# reasons (shown in the UI)
R_BELOW_THRESHOLD = "below_review_threshold"      # NOT_FLAGGED: not a guarantee it's absent
R_VERIFICATION_FAILED = "verification_failed"     # GLM error/unparseable after retry
R_QUOTE_NOT_FOUND = "quote_not_found"             # GLM present, quote fails verification
R_MODELS_DISAGREE = "models_disagree"             # p >= T_hi but GLM says absent
R_UNCERTAIN_UNVERIFIED = "uncertain_unverified"   # mid band, present, unverified quote
R_UNCERTAIN = "uncertain"                         # mid band, GLM absent
R_MID_BAND_REVIEW = "mid_band_verified_review"    # mid band, GLM found + quote verified, but this
                                                  # check's measured mid-band precision is low (no_escalation)


class Thresholds:
    """0 < T_gate <= T_lo <= T_flag <= T_hi < 1, enforced in code."""

    def __init__(self, t_gate: float, t_lo: float, t_flag: float, t_hi: float):
        vals = [t_gate, t_lo, t_flag, t_hi]
        assert all(0 < v < 1 for v in vals), vals
        assert t_gate <= t_lo <= t_flag <= t_hi, f"ordering violated: {vals}"
        self.t_gate, self.t_lo, self.t_flag, self.t_hi = t_gate, t_lo, t_flag, t_hi
        # §5.3: checks whose M4 escalated precision came out under 0.8 send mid-band
        # verified matches to ASK_A_LAWYER (uncertain) instead of CONFIRMED·escalated
        self.no_escalation = False


def bucket(check: Check, p: float | None, glm, quote_check, th: Thresholds) -> tuple[str, str, bool]:
    """Returns (bucket, reason, escalated). `glm` is a GlmResult or None (not called);
    `quote_check` is a verify.QuoteCheck or None. `p is None` means Rune returned
    no answer for this check: that's a failure, never "absent" (review #2)."""
    if p is None:
        return ASK_A_LAWYER, R_VERIFICATION_FAILED, False
    if p < th.t_lo:
        return NOT_FLAGGED, R_BELOW_THRESHOLD, False

    if glm is None or getattr(glm, "failed", False):
        return ASK_A_LAWYER, R_VERIFICATION_FAILED, False

    verified = bool(quote_check and quote_check.found)

    if p >= th.t_hi:
        if glm.present and verified:
            return CONFIRMED, "", False
        if glm.present and not verified:
            return ASK_A_LAWYER, R_QUOTE_NOT_FOUND, False
        if not glm.present:
            return ASK_A_LAWYER, R_MODELS_DISAGREE, False

    # mid band: T_lo <= p < T_hi
    if glm.present and verified:
        if getattr(th, "no_escalation", False):
            return ASK_A_LAWYER, R_MID_BAND_REVIEW, False
        return CONFIRMED, "escalated", True
    if glm.present and not verified:
        return ASK_A_LAWYER, R_UNCERTAIN_UNVERIFIED, False
    return ASK_A_LAWYER, R_UNCERTAIN, False
