"""Tests for windows/logging_config.py -- confirms real structured (JSON)
output, not just that logging doesn't crash."""
import json
import logging
import sys
from io import StringIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import logging_config  # noqa: E402


def test_configure_logging_produces_valid_json(monkeypatch):
    buf = StringIO()
    logging_config.configure_logging("INFO")
    # Redirect the handler we just installed to our buffer instead of stdout.
    root = logging.getLogger()
    root.handlers[0].stream = buf

    log = logging.getLogger("orlint.test")
    log.info("hello world", extra={"component": "test", "count": 3})

    line = buf.getvalue().strip()
    parsed = json.loads(line)  # raises if this isn't real JSON
    assert parsed["message"] == "hello world"
    assert parsed["level"] == "INFO"
    assert parsed["logger"] == "orlint.test"
    assert parsed["component"] == "test"
    assert parsed["count"] == 3
    assert "timestamp" in parsed


def test_configure_logging_is_idempotent():
    logging_config.configure_logging("INFO")
    logging_config.configure_logging("DEBUG")
    # Must not accumulate duplicate handlers across repeated calls.
    assert len(logging.getLogger().handlers) == 1


def test_exception_info_is_captured():
    buf = StringIO()
    logging_config.configure_logging("INFO")
    logging.getLogger().handlers[0].stream = buf

    log = logging.getLogger("orlint.test.exc")
    try:
        raise ValueError("boom")
    except ValueError:
        log.exception("something failed")

    parsed = json.loads(buf.getvalue().strip())
    assert "exception" in parsed
    assert "ValueError: boom" in parsed["exception"]
