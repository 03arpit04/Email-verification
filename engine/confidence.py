"""
Orlint Verification Engine -- confidence/quality scoring.

ARCHITECTURE.md SS11: still explicitly DRAFT, a hypothesis pending real
Phase 4 data, not a settled scoring formula. This module implements one
concrete, documented mapping so Sprint 2 has real working code to test --
not a claim that these thresholds are final. Revisit with real reply/bounce
data before treating any of this as load-bearing (per SS11's own stated
caveat, unchanged from v1).

Derived directly from Reacher's own documented is_reachable rule
(REACHER_TECHNICAL_REFERENCE.md SS6, confirmed from source): risky if
disposable/role-account/catch-all/full-inbox, invalid if not-deliverable/
can't-connect/disabled, else safe, unknown if the SMTP check itself
errored. This maps that 4-value verdict onto Orlint's own separate
quality/result/confidence_tier vocabulary (ARCHITECTURE.md SS6) -- a
different vocabulary that does not collapse to a 1:1 rename, since
`result` has a `catch_all` value with no equivalent in `is_reachable`.
"""
from __future__ import annotations


def score(is_reachable: str, is_catch_all: bool) -> tuple[str, str, str]:
    """Returns (quality, result, confidence_tier) for a given Reacher
    is_reachable verdict. is_catch_all is passed separately because it
    changes `result` (a distinct value in Orlint's own vocabulary) even
    though Reacher already folds catch-all into is_reachable=="risky"."""
    if is_reachable == "safe":
        return "good", "ok", "high"
    if is_reachable == "risky":
        result = "catch_all" if is_catch_all else "ok"
        return "risky", result, "medium"
    if is_reachable == "invalid":
        return "bad", "invalid", "low"
    # "unknown", or any value Reacher might add later that we don't
    # recognize. Never "good" -- but also never "bad": unknown means the
    # SMTP check itself errored (greylisting, timeout, block), a TRANSIENT
    # condition, not a verdict on the mailbox. The real Tool-1 labels these
    # risky/unknown, and stage5c_cascade_verify.py drops quality=="bad"
    # rows before it ever checks for transience -- mapping unknown to "bad"
    # here (as a first draft of this file did) silently removed every
    # transient failure from the escalation pool. Found live in Sprint 4's
    # first real batch, not in review.
    return "risky", "unknown", "low"
