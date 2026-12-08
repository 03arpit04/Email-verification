"""Tests for confidence.py -- ARCHITECTURE.md SS11's still-DRAFT scoring
rule. Pure function, no mocking needed; every is_reachable branch documented
in REACHER_TECHNICAL_REFERENCE.md SS6 is covered explicitly."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import confidence  # noqa: E402


def test_safe_is_high_confidence_ok():
    quality, result, tier = confidence.score("safe", is_catch_all=False)
    assert (quality, result, tier) == ("good", "ok", "high")


def test_risky_catch_all_maps_to_catch_all_result():
    quality, result, tier = confidence.score("risky", is_catch_all=True)
    assert (quality, result, tier) == ("risky", "catch_all", "medium")


def test_risky_non_catch_all_maps_to_ok_result():
    """Risky can be disposable/role-account/full-inbox without being
    catch-all -- result should stay "ok" (deliverable), quality still
    reflects the risk."""
    quality, result, tier = confidence.score("risky", is_catch_all=False)
    assert (quality, result, tier) == ("risky", "ok", "medium")


def test_invalid_is_low_confidence():
    quality, result, tier = confidence.score("invalid", is_catch_all=False)
    assert (quality, result, tier) == ("bad", "invalid", "low")


def test_unknown_is_risky_transient_not_a_final_bad():
    """unknown = the SMTP check itself errored (transient), not a mailbox
    verdict. Real Tool-1 labels these risky/unknown, and stage5c drops
    quality=="bad" rows before checking transience -- so "bad" here would
    silently remove every transient failure from the escalation pool
    (found live in Sprint 4's first real batch)."""
    quality, result, tier = confidence.score("unknown", is_catch_all=False)
    assert (quality, result, tier) == ("risky", "unknown", "low")


def test_unrecognized_verdict_treated_conservatively():
    """A future Reacher version adding a new is_reachable value should
    never silently default to "good" -- and also never to "bad" (a final
    drop verdict downstream); risky/unknown keeps it escalation-eligible."""
    quality, result, tier = confidence.score("some_future_value", is_catch_all=False)
    assert quality == "risky"
    assert result == "unknown"
    assert tier == "low"
