"""Tests for engine/main.py -- /healthz and /version only, per Sprint 1's
scope. No real Reacher exists yet (Sprint 3), so reacher_reachable=False
is the correct, expected outcome here, not a failure to work around.

main.py now calls load_config() at module import time (fail-loud-at-boot,
post-review fix) -- so ORLINT_API_KEY must be set in the environment
*before* `import main` runs at all, or test collection itself fails with
ConfigError. That's deliberate: it's the same guarantee production gets."""
import importlib
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

os.environ.setdefault("ORLINT_API_KEY", "test-secret")

import main  # noqa: E402
import config as engine_config  # noqa: E402
from models import NormalizedResult  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app)


class _FakeProvider:
    """Sprint 2's /api/v1/verify tests stub main._provider directly rather
    than exercising a real ReacherProvider -- providers/reacher.py already
    has its own dedicated, fully-covered test file
    (test_reacher_provider.py). These tests exist to prove main.py's own
    responsibilities: auth, request validation, and thread-pool offload."""

    def __init__(self, result=None, exception=None):
        self._result = result
        self._exception = exception
        self.calls = []

    def verify(self, email):
        self.calls.append(email)
        if self._exception is not None:
            raise self._exception
        return self._result


_FAKE_RESULT = NormalizedResult(
    email="person@example.com",
    quality="good",
    result="ok",
    confidence_tier="high",
    provider="reacher",
    latency_ms=42,
    catch_all=False,
    disposable=False,
    role_account=False,
    error_reason=None,
    raw_response_json={"is_reachable": "safe"},
)


def test_version_endpoint_reports_empty_when_reacher_unreachable(monkeypatch):
    """No real Reacher container is running in this test process, so
    provider_versions stays {} -- the honest outcome, not a hardcoded one."""
    monkeypatch.setattr(main.urllib.request, "urlopen",
                         lambda *a, **k: (_ for _ in ()).throw(OSError("no Reacher")))
    resp = client.get("/version")
    assert resp.status_code == 200
    body = resp.json()
    assert body["engine_version"] == main.ENGINE_VERSION
    assert body["provider_versions"] == {}


def test_version_endpoint_reports_real_reacher_version(monkeypatch):
    """Fixed post-review: /version previously NEVER populated
    provider_versions, even when Reacher was reachable. Confirms the fetch
    + parse actually works against a Reacher-shaped /version body."""
    class _FakeResp:
        status = 200
        def read(self):
            return b'{"version": "0.10.42"}'
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    requested = []

    def fake_urlopen(url, timeout=None):
        requested.append(url)
        return _FakeResp()

    monkeypatch.setattr(main.urllib.request, "urlopen", fake_urlopen)

    resp = client.get("/version")
    assert resp.status_code == 200
    body = resp.json()
    assert body["provider_versions"] == {"reacher": "0.10.42"}
    assert requested[0].endswith("/version")


def test_healthz_reports_reacher_unreachable_when_none_running(monkeypatch):
    """This is the expected, correct Sprint 1 state -- no Reacher container
    exists yet. A 503 here is the health check working correctly, not a bug."""
    monkeypatch.setenv("ORLINT_API_KEY", "secret")
    monkeypatch.setenv("REACHER_INTERNAL_HOST", "nonexistent-host-for-test")
    monkeypatch.setenv("REACHER_INTERNAL_PORT", "1")

    resp = client.get("/healthz")
    assert resp.status_code == 503
    body = resp.json()
    assert body["engine"] == "ok"
    assert body["config_loaded"] is True
    assert body["reacher_reachable"] is False
    assert body["reacher_check_method"] == "version_endpoint"


def test_healthz_reports_config_not_loaded_when_api_key_missing(monkeypatch):
    monkeypatch.delenv("ORLINT_API_KEY", raising=False)

    resp = client.get("/healthz")
    assert resp.status_code == 503
    body = resp.json()
    assert body["config_loaded"] is False
    assert body["reacher_reachable"] is False


def test_healthz_only_ever_requests_version(monkeypatch):
    """Confirms the health check's real, executed behavior only ever
    requests /version -- per ARCHITECTURE.md SS7, a health check must never
    reach /v1/check_email. Checking the actual URL passed to urlopen, not a
    source-text search (which false-positived on the function's own
    docstring mentioning /v1/check_email to explain what it avoids)."""
    requested_urls = []

    def fake_urlopen(url, timeout=None):
        requested_urls.append(url)
        raise OSError("simulated: nothing listening")

    monkeypatch.setattr(main.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("ORLINT_API_KEY", "secret")

    client.get("/healthz")

    assert len(requested_urls) == 1
    assert requested_urls[0].endswith("/version")
    assert "/v1/check_email" not in requested_urls[0]


def test_verify_returns_normalized_result_with_valid_key(monkeypatch):
    fake = _FakeProvider(result=_FAKE_RESULT)
    monkeypatch.setattr(main, "_provider", fake)

    resp = client.post(
        "/api/v1/verify",
        json={"email": "person@example.com"},
        headers={"x-orlint-key": "test-secret"},
    )

    assert resp.status_code == 200
    assert resp.json() == _FAKE_RESULT.to_dict()
    assert fake.calls == ["person@example.com"]


def test_verify_rejects_missing_key(monkeypatch):
    fake = _FakeProvider(result=_FAKE_RESULT)
    monkeypatch.setattr(main, "_provider", fake)

    resp = client.post("/api/v1/verify", json={"email": "person@example.com"})

    assert resp.status_code == 401
    assert fake.calls == []  # auth must fail before the provider is ever called


def test_verify_rejects_wrong_key(monkeypatch):
    fake = _FakeProvider(result=_FAKE_RESULT)
    monkeypatch.setattr(main, "_provider", fake)

    resp = client.post(
        "/api/v1/verify",
        json={"email": "person@example.com"},
        headers={"x-orlint-key": "wrong-key"},
    )

    assert resp.status_code == 401
    assert fake.calls == []


def test_verify_rejects_empty_email(monkeypatch):
    fake = _FakeProvider(result=_FAKE_RESULT)
    monkeypatch.setattr(main, "_provider", fake)

    resp = client.post(
        "/api/v1/verify",
        json={"email": "   "},
        headers={"x-orlint-key": "test-secret"},
    )

    assert resp.status_code == 400
    assert fake.calls == []


def test_verify_rejects_oversized_email(monkeypatch):
    """Found by the production-validation audit (2026-07-17): confirmed
    live that a 2MB email string previously reached ReacherProvider.verify()
    with a real 200 response -- no length bound existed. 320 is RFC
    3696/5321's real practical max total email length. Also confirms this
    Pydantic-level rejection happens without ever calling the provider."""
    fake = _FakeProvider(result=_FAKE_RESULT)
    monkeypatch.setattr(main, "_provider", fake)

    resp = client.post(
        "/api/v1/verify",
        json={"email": ("a" * 400) + "@example.com"},
        headers={"x-orlint-key": "test-secret"},
    )

    assert resp.status_code == 422
    assert fake.calls == []


def test_verify_rejects_missing_email_field():
    resp = client.post(
        "/api/v1/verify",
        json={},
        headers={"x-orlint-key": "test-secret"},
    )

    assert resp.status_code == 422  # pydantic validation, not our own check


def test_verify_converts_provider_exception_to_well_formed_result(monkeypatch):
    """Behavior changed by the production-validation audit (2026-07-17):
    previously an unexpected exception escaping the provider became a bare
    500 with no NormalizedResult at all -- violating this endpoint's own
    documented contract ("never a silent wrong answer, always
    error_reason"). Now it's caught, logged, and returned as a normal
    200 with a transient risky/unknown result carrying the real exception
    detail in error_reason -- the same shape a Reacher transport failure
    already produces, so callers have one consistent failure shape instead
    of two (a JSON body vs. a bare 500)."""
    fake = _FakeProvider(exception=RuntimeError("unexpected"))
    monkeypatch.setattr(main, "_provider", fake)

    resp = client.post(
        "/api/v1/verify",
        json={"email": "person@example.com"},
        headers={"x-orlint-key": "test-secret"},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["quality"] == "risky"
    assert body["result"] == "unknown"
    assert "unexpected error" in body["error_reason"]
    assert "RuntimeError" in body["error_reason"]


def test_module_import_fails_loud_when_api_key_missing(monkeypatch):
    """The actual fail-loud-at-boot guarantee: reload main.py with
    ORLINT_API_KEY unset and confirm the import itself raises ConfigError,
    instead of silently starting up (the pre-fix behavior a live check
    confirmed: `/version` used to return 200 OK with no key set at all)."""
    monkeypatch.delenv("ORLINT_API_KEY", raising=False)

    try:
        with pytest.raises(engine_config.ConfigError):
            importlib.reload(main)
    finally:
        # Restore real module state for every test that runs after this one.
        monkeypatch.setenv("ORLINT_API_KEY", "test-secret")
        importlib.reload(main)
