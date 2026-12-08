"""
Orlint Verification Engine -- catch-all workflow decision.

ARCHITECTURE.md SS12: still DRAFT, unchanged from v1 SS10 -- steps 1-2
(own history, pattern-hint) are explicitly deferred to Phase 6, when real
contact_db integration happens. This module implements only what's left
for now: the immediate pass/escalate call for a single verification,
independent of history.

Open question, named honestly rather than silently resolved: the
component table (ARCHITECTURE.md SS3) describes this module's output as a
"pass/escalate flag," but SS6's canonical NormalizedResult schema has no
field for it -- the wire contract is frozen to exactly the fields listed
there. `decide()` is therefore an internal decision, not yet attached to
the API response. Whoever builds dispatcher.py (a later sprint) needs to
either call this directly, or SS6 needs an explicit schema addition --
that's a real open question for that sprint, not one to resolve here by
silently inventing an extra response field.
"""
from __future__ import annotations


def decide(is_catch_all: bool) -> str:
    """"escalate" or "pass". Catch-all domains cannot be trusted at their
    own word (REACHER_TECHNICAL_REFERENCE.md SS6: is_deliverable is
    optimistically true by construction on a catch-all domain) -- this is
    the one signal this module currently acts on."""
    return "escalate" if is_catch_all else "pass"
