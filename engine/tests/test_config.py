"""Tests for engine/config.py."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import config as engine_config  # noqa: E402


def test_missing_api_key_fails_loud(monkeypatch):
    monkeypatch.delenv("ORLINT_API_KEY", raising=False)
    with pytest.raises(engine_config.ConfigError):
        engine_config.load_config()


def test_defaults_applied_when_optional_settings_absent(monkeypatch):
    monkeypatch.setenv("ORLINT_API_KEY", "secret")
    monkeypatch.delenv("REACHER_INTERNAL_HOST", raising=False)
    monkeypatch.delenv("REACHER_INTERNAL_PORT", raising=False)
    monkeypatch.delenv("ENGINE_MAX_RETRIES", raising=False)

    cfg = engine_config.load_config()
    assert cfg.orlint_api_key == "secret"
    assert cfg.reacher_internal_host == "reacher"
    assert cfg.reacher_internal_port == 8080
    assert cfg.engine_max_retries == 2


def test_explicit_values_override_defaults(monkeypatch):
    monkeypatch.setenv("ORLINT_API_KEY", "secret")
    monkeypatch.setenv("REACHER_INTERNAL_HOST", "custom-host")
    monkeypatch.setenv("REACHER_INTERNAL_PORT", "9999")
    monkeypatch.setenv("ENGINE_MAX_RETRIES", "5")

    cfg = engine_config.load_config()
    assert cfg.reacher_internal_host == "custom-host"
    assert cfg.reacher_internal_port == 9999
    assert cfg.engine_max_retries == 5


def test_empty_api_key_is_treated_as_missing(monkeypatch):
    monkeypatch.setenv("ORLINT_API_KEY", "   ")
    with pytest.raises(engine_config.ConfigError):
        engine_config.load_config()


def test_reacher_shared_secret_defaults_to_empty(monkeypatch):
    monkeypatch.setenv("ORLINT_API_KEY", "secret")
    monkeypatch.delenv("REACHER_SHARED_SECRET", raising=False)
    cfg = engine_config.load_config()
    assert cfg.reacher_shared_secret == ""


def test_reacher_shared_secret_uses_explicit_value(monkeypatch):
    monkeypatch.setenv("ORLINT_API_KEY", "secret")
    monkeypatch.setenv("REACHER_SHARED_SECRET", "reacher-secret-123")
    cfg = engine_config.load_config()
    assert cfg.reacher_shared_secret == "reacher-secret-123"


def test_negative_max_retries_fails_loud(monkeypatch):
    """Regression test, production-validation audit: a negative value
    previously made providers/reacher.py's retry loop never execute at
    all (attempts <= 0), silently skipping every real Reacher call while
    /healthz's separate reachability check kept reporting healthy. Now
    fails loud at config-load time instead of producing a total, invisible
    outage."""
    monkeypatch.setenv("ORLINT_API_KEY", "secret")
    monkeypatch.setenv("ENGINE_MAX_RETRIES", "-1")
    with pytest.raises(engine_config.ConfigError, match="ENGINE_MAX_RETRIES"):
        engine_config.load_config()
