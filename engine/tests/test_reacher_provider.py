"""Tests for providers/reacher.py -- fully mocked Reacher HTTP responses
(httpx.MockTransport), zero real infrastructure, per the roadmap's Sprint 2
scope. Every branch REACHER_TECHNICAL_REFERENCE.md SS6/SS8 documents is
covered explicitly: safe/invalid/risky/unknown, catch-all, disposable,
role-account, malformed-JSON-shaped error, retryable 5xx, non-retryable
400/429, and network-level failure."""
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from providers.reacher import ReacherProvider  # noqa: E402


def _client_returning(*responses):
    """Each call to the mock transport returns the next response in order;
    once exhausted, repeats the last one (so tests can assert "never called
    again" separately rather than crashing on an unexpected extra call)."""
    responses = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        if len(responses) > 1:
            return responses.pop(0)
        return responses[0]

    return httpx.Client(transport=httpx.MockTransport(handler))


def _reacher_json(is_reachable, *, is_catch_all=False, is_disposable=False, is_role_account=False):
    return {
        "input": "person@example.com",
        "is_reachable": is_reachable,
        "misc": {
            "is_disposable": is_disposable,
            "is_role_account": is_role_account,
            "is_b2c": False,
        },
        "mx": {"accepts_mail": True},
        "smtp": {
            "can_connect_smtp": True,
            "is_catch_all": is_catch_all,
            "is_deliverable": is_reachable == "safe",
            "has_full_inbox": False,
            "is_disabled": False,
        },
        "syntax": {"is_valid_syntax": True, "suggestion": None},
        "debug": {"duration": {"secs": 0, "nanos": 0}},
    }


def test_safe_response_maps_to_ok_high_confidence():
    client = _client_returning(httpx.Response(200, json=_reacher_json("safe")))
    provider = ReacherProvider("http://reacher:8080", max_retries=2, client=client)

    result = provider.verify("person@example.com")

    assert result.quality == "good"
    assert result.result == "ok"
    assert result.confidence_tier == "high"
    assert result.provider == "reacher"
    assert result.error_reason is None
    assert result.raw_response_json["is_reachable"] == "safe"
    assert result.latency_ms >= 0


def test_risky_catch_all_maps_to_catch_all_result_and_flag():
    client = _client_returning(
        httpx.Response(200, json=_reacher_json("risky", is_catch_all=True))
    )
    provider = ReacherProvider("http://reacher:8080", max_retries=2, client=client)

    result = provider.verify("person@example.com")

    assert result.result == "catch_all"
    assert result.catch_all is True
    assert result.confidence_tier == "medium"


def test_invalid_response_maps_to_bad_low_confidence():
    client = _client_returning(httpx.Response(200, json=_reacher_json("invalid")))
    provider = ReacherProvider("http://reacher:8080", max_retries=2, client=client)

    result = provider.verify("person@example.com")

    assert result.quality == "bad"
    assert result.result == "invalid"
    assert result.confidence_tier == "low"


def test_unknown_response_maps_to_risky_transient():
    client = _client_returning(httpx.Response(200, json=_reacher_json("unknown")))
    provider = ReacherProvider("http://reacher:8080", max_retries=2, client=client)

    result = provider.verify("person@example.com")

    assert result.result == "unknown"
    assert result.quality == "risky"  # transient, escalation-eligible -- never "bad"
    assert result.confidence_tier == "low"


def test_disposable_and_role_account_pass_through():
    client = _client_returning(
        httpx.Response(200, json=_reacher_json("risky", is_disposable=True, is_role_account=True))
    )
    provider = ReacherProvider("http://reacher:8080", max_retries=2, client=client)

    result = provider.verify("person@example.com")

    assert result.disposable is True
    assert result.role_account is True


def test_malformed_json_response_is_handled_defensively():
    """REACHER_TECHNICAL_REFERENCE.md SS5/SS8: malformed JSON on 200 is not
    a real Reacher shape but must never crash our translation layer."""
    client = _client_returning(httpx.Response(200, content=b"not json at all"))
    provider = ReacherProvider("http://reacher:8080", max_retries=2, client=client)

    result = provider.verify("person@example.com")

    assert result.error_reason is not None
    assert result.result == "unknown"
    assert result.quality == "risky"  # transport failure = transient, not a mailbox verdict


def test_500_is_retried_and_succeeds_on_second_attempt():
    client = _client_returning(
        httpx.Response(500, json={"error": "internal error"}),
        httpx.Response(200, json=_reacher_json("safe")),
    )
    provider = ReacherProvider("http://reacher:8080", max_retries=2, client=client)

    result = provider.verify("person@example.com")

    assert result.error_reason is None
    assert result.result == "ok"


def test_500_exhausts_retries_and_surfaces_error():
    client = _client_returning(httpx.Response(500, json={"error": "internal error"}))
    provider = ReacherProvider("http://reacher:8080", max_retries=2, client=client)

    result = provider.verify("person@example.com")

    assert result.error_reason is not None
    assert "500" in result.error_reason
    assert result.result == "unknown"


def test_429_is_not_retried():
    """A 429 is Reacher telling us to back off -- retrying immediately
    would defeat its own throttle, so this must surface on the first call,
    not be retried like a 5xx."""
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        return httpx.Response(429, json={"error": "Rate limit second exceeded, please wait 1s"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = ReacherProvider("http://reacher:8080", max_retries=2, client=client)

    result = provider.verify("person@example.com")

    assert call_count["n"] == 1
    assert result.error_reason is not None
    assert "429" in result.error_reason


def test_400_is_not_retried():
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        return httpx.Response(400, json={"error": "to_email field is required."})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = ReacherProvider("http://reacher:8080", max_retries=2, client=client)

    result = provider.verify("")

    assert call_count["n"] == 1
    assert result.error_reason is not None
    assert "400" in result.error_reason


def test_network_error_exhausts_retries_and_surfaces_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = ReacherProvider("http://reacher:8080", max_retries=2, client=client)

    result = provider.verify("person@example.com")

    assert result.error_reason is not None
    assert "network error" in result.error_reason


def test_shared_secret_sends_x_reacher_secret_header():
    captured_headers = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(request.headers)
        return httpx.Response(200, json=_reacher_json("safe"))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = ReacherProvider(
        "http://reacher:8080", max_retries=2, client=client, shared_secret="reacher-secret-123"
    )

    provider.verify("person@example.com")

    assert captured_headers.get("x-reacher-secret") == "reacher-secret-123"


def test_no_shared_secret_sends_no_header():
    captured_headers = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(request.headers)
        return httpx.Response(200, json=_reacher_json("safe"))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = ReacherProvider("http://reacher:8080", max_retries=2, client=client)

    provider.verify("person@example.com")

    assert "x-reacher-secret" not in captured_headers


def test_non_dict_200_response_is_handled_defensively():
    """Regression test, production-validation audit: a 200 with
    valid-but-non-object JSON (e.g. a bare list) previously reached
    _translate()'s raw.get("misc") uncaught, raising AttributeError instead
    of the same defensive "malformed response" handling already applied to
    genuinely-invalid JSON text a few lines up."""
    client = _client_returning(httpx.Response(200, json=["not", "an", "object"]))
    provider = ReacherProvider("http://reacher:8080", max_retries=2, client=client)

    result = provider.verify("person@example.com")

    assert result.error_reason is not None
    assert result.result == "unknown"
    assert result.quality == "risky"


def test_stringified_boolean_fields_do_not_invert():
    """Regression test, production-validation audit: bool() on a non-bool
    value checks Python truthiness, not the value's real meaning --
    bool("false") is True. isinstance-style `is True` comparison treats
    any non-real-boolean value as False (the safe default) instead of
    silently inverting the classification."""
    raw = _reacher_json("safe")
    raw["smtp"]["is_catch_all"] = "false"
    raw["misc"]["is_disposable"] = "false"
    raw["misc"]["is_role_account"] = "false"
    client = _client_returning(httpx.Response(200, json=raw))
    provider = ReacherProvider("http://reacher:8080", max_retries=2, client=client)

    result = provider.verify("person@example.com")

    assert result.catch_all is False
    assert result.disposable is False
    assert result.role_account is False


def test_negative_max_retries_still_attempts_at_least_once():
    """Regression test, production-validation audit: previously a negative
    max_retries made `attempts = max_retries + 1 <= 0`, so `range(attempts)`
    never ran the loop body -- Reacher was never actually called, and the
    call silently 'succeeded' at the HTTP level with a generic transient
    result. Defense in depth alongside config.py now rejecting this value
    at load time -- the provider itself must never produce this blind spot
    even if constructed directly with a bad value."""
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        return httpx.Response(200, json=_reacher_json("safe"))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = ReacherProvider("http://reacher:8080", max_retries=-5, client=client)

    result = provider.verify("person@example.com")

    assert call_count["n"] == 1
    assert result.result == "ok"


def test_network_error_then_success_recovers():
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(200, json=_reacher_json("safe"))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = ReacherProvider("http://reacher:8080", max_retries=2, client=client)

    result = provider.verify("person@example.com")

    assert result.error_reason is None
    assert result.result == "ok"
    assert attempts["n"] == 2
