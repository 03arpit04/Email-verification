"""Tests for catchall.py -- ARCHITECTURE.md SS12's still-DRAFT catch-all
workflow decision. Not yet wired to any caller (see catchall.py's own
docstring) -- these tests confirm the standalone decision function itself."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import catchall  # noqa: E402


def test_catch_all_escalates():
    assert catchall.decide(is_catch_all=True) == "escalate"


def test_non_catch_all_passes():
    assert catchall.decide(is_catch_all=False) == "pass"
