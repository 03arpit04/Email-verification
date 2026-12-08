"""
Orlint Verification Engine -- Provider interface.

ARCHITECTURE.md SS16's Provider Protocol, unchanged. `verify()` is
deliberately a plain blocking call -- Reacher's own SMTP work is inherently
blocking I/O with no async client available. The danger this creates (a
call inside an `async def` route blocking FastAPI's single event loop for
the full duration of an SMTP conversation) is main.py's responsibility to
avoid, by offloading every `verify()` call to a thread-pool executor
rather than awaiting it directly -- not this file's concern.

Deliberately NOT building here: a provider registry, fallback chains,
provider-selection config. `providers/reacher.py` is still the only
implementation that exists -- none of that machinery has a second provider
to justify it yet (SS16's explicit "unnecessary infrastructure" call).
"""
from __future__ import annotations

from typing import Protocol

from models import NormalizedResult


class Provider(Protocol):
    def verify(self, email: str) -> NormalizedResult: ...
