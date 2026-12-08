"""Tests for windows/engine_client.py -- a REAL local HTTP server per test
(stdlib http.server on an ephemeral port), not a mocked urllib. The client's
whole job is transport; mocking the transport away would leave nothing real
under test."""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
from engine_client import EngineClient, EngineClientError  # noqa: E402

GOOD_RESULT = {
    "email": "a@b.com", "quality": "good", "result": "ok",
    "confidence_tier": "high", "provider": "reacher", "latency_ms": 42,
    "catch_all": False, "disposable": False, "role_account": False,
    "error_reason": None, "raw_response_json": {},
}


class _Handler(BaseHTTPRequestHandler):
    # Class attributes configured per-test
    status = 200
    body: bytes = json.dumps(GOOD_RESULT).encode()
    seen: list = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        type(self).seen.append({
            "path": self.path,
            "key": self.headers.get("X-Orlint-Key"),
            "body": self.rfile.read(length),
        })
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(type(self).body)

    def log_message(self, *args):  # keep test output clean
        pass


@pytest.fixture
def server():
    handler = type("H", (_Handler,), {"seen": []})
    srv = HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", handler
    srv.shutdown()
    srv.server_close()


def test_success_returns_result_and_windows_latency(server):
    base, handler = server
    client = EngineClient(base, "the-key", timeout_seconds=5)
    result, latency_ms = client.verify("a@b.com")
    assert result == GOOD_RESULT
    assert isinstance(latency_ms, int) and latency_ms >= 0
    # One call only -- this client never retries (ARCHITECTURE.md SS6)
    assert len(handler.seen) == 1
    assert handler.seen[0]["path"] == "/api/v1/verify"
    assert handler.seen[0]["key"] == "the-key"
    assert json.loads(handler.seen[0]["body"]) == {"email": "a@b.com"}


def test_http_error_raises_and_does_not_retry(server):
    base, handler = server
    handler.status = 401
    handler.body = b'{"detail": "missing or invalid X-Orlint-Key"}'
    client = EngineClient(base, "wrong-key", timeout_seconds=5)
    with pytest.raises(EngineClientError, match="HTTP 401"):
        client.verify("a@b.com")
    assert len(handler.seen) == 1  # no retry on failure either


def test_malformed_json_raises(server):
    base, handler = server
    handler.body = b"this is not json"
    client = EngineClient(base, "the-key", timeout_seconds=5)
    with pytest.raises(EngineClientError, match="malformed JSON"):
        client.verify("a@b.com")


def test_unexpected_shape_raises(server):
    base, handler = server
    handler.body = b'{"unrelated": true}'
    client = EngineClient(base, "the-key", timeout_seconds=5)
    with pytest.raises(EngineClientError, match="unexpected response shape"):
        client.verify("a@b.com")


def test_connection_refused_raises():
    # Port 9 (discard) on localhost -- nothing listens there
    client = EngineClient("http://127.0.0.1:9", "the-key", timeout_seconds=2)
    with pytest.raises(EngineClientError, match="network error"):
        client.verify("a@b.com")


def test_bare_hostname_gets_https_scheme():
    client = EngineClient("verify.orlint.com", "k", timeout_seconds=1)
    assert client._verify_url == "https://verify.orlint.com/api/v1/verify"


def test_explicit_http_scheme_kept():
    client = EngineClient("http://localhost:8000", "k", timeout_seconds=1)
    assert client._verify_url == "http://localhost:8000/api/v1/verify"


def test_http_scheme_kept_for_loopback_ip():
    client = EngineClient("http://127.0.0.1:8000", "k", timeout_seconds=1)
    assert client._verify_url == "http://127.0.0.1:8000/api/v1/verify"


def test_http_scheme_rejected_for_real_hostname():
    """Regression test, production-validation audit (security review):
    previously ANY explicit http:// prefix was accepted verbatim -- so a
    Sprint 6 cutover edit that repoints ENGINE_HOSTNAME at the real VPS but
    leaves http:// in place would silently send ORLINT_API_KEY in
    cleartext. Now refused outright for any non-loopback host."""
    with pytest.raises(ValueError, match="cleartext"):
        EngineClient("http://verify.orlint.com", "k", timeout_seconds=1)
