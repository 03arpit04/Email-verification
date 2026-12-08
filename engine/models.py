"""
Orlint Verification Engine -- NormalizedResult, the one shared type.

ARCHITECTURE.md SS6 is the single canonical definition -- every field here
matches that list exactly, no more, no less. The real-duplicated-content
threshold this file exists to satisfy is now met (main.py, providers/reacher.py,
confidence.py, and catchall.py all share this type), which is what
justifies this file existing at all per SS5's own "no unnecessary
abstractions" rule -- it was deliberately dropped in an earlier revision
until that was true.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Optional


@dataclass(frozen=True)
class NormalizedResult:
    email: str
    quality: str              # good | risky | bad
    result: str                # ok | catch_all | invalid | unknown
    confidence_tier: str        # high | medium | low
    provider: str
    latency_ms: int
    catch_all: bool
    disposable: bool
    role_account: bool
    error_reason: Optional[str]
    raw_response_json: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
