"""
Orlint Verification Engine -- Windows-side structured logging.

Stdlib-only (no structlog or similar) -- a JSON-line formatter is simple
enough to write directly, and this project's own "no unnecessary
infrastructure" principle applies to dependencies too, not just servers.

Distinct from windows/logger.py (Sprint 4 of the roadmap) on purpose:
this module configures *operational/diagnostic* logging (what a human
watches in a terminal or log file to see what the process is doing).
logger.py's job is writing verification *results* into SQLite -- a
different concern, not to be conflated with this one.
"""
from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone


class JsonFormatter(logging.Formatter):
    """One JSON object per line: timestamp, level, logger name, message,
    plus any extra fields passed via logging's `extra=` kwarg."""

    _RESERVED = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys())

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        for key, value in record.__dict__.items():
            if key not in self._RESERVED and key not in payload:
                payload[key] = value
        return json.dumps(payload, default=str)


def configure_logging(level: str = "INFO") -> None:
    """Call once, at process startup. Idempotent -- safe to call more than
    once (clears prior handlers first) so tests can call it freely without
    accumulating duplicate log lines."""
    root = logging.getLogger()
    root.handlers.clear()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))


if __name__ == "__main__":
    configure_logging()
    log = logging.getLogger("orlint.verification.smoke_test")
    log.info("Logging configured", extra={"component": "windows", "sprint": 1})
