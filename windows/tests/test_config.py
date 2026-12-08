"""Tests for windows/config.py."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import config as windows_config  # noqa: E402


def test_defaults_when_nothing_set(monkeypatch):
    for var in ("VERIFICATION_DB", "ENGINE_HOSTNAME", "ORLINT_API_KEY",
                "DISPATCHER_TIMEOUT_SECONDS", "DISPATCHER_MAX_WORKERS",
                "USE_ENGINE_AS_TOOL1"):
        monkeypatch.delenv(var, raising=False)

    cfg = windows_config.load_config(require_engine_settings=False)
    assert cfg.dispatcher_timeout_seconds == 8
    assert cfg.dispatcher_max_workers == 20
    assert cfg.use_engine_as_tool1 is False
    assert cfg.engine_hostname == ""


def test_require_engine_settings_fails_loud_when_missing(monkeypatch):
    monkeypatch.delenv("ENGINE_HOSTNAME", raising=False)
    monkeypatch.delenv("ORLINT_API_KEY", raising=False)
    with pytest.raises(windows_config.ConfigError):
        windows_config.load_config(require_engine_settings=True)


def test_require_engine_settings_succeeds_when_present(monkeypatch):
    monkeypatch.setenv("ENGINE_HOSTNAME", "verify.orlint.com")
    monkeypatch.setenv("ORLINT_API_KEY", "secret123")
    cfg = windows_config.load_config(require_engine_settings=True)
    assert cfg.engine_hostname == "verify.orlint.com"
    assert cfg.orlint_api_key == "secret123"


def test_invalid_integer_env_var_raises(monkeypatch):
    monkeypatch.setenv("DISPATCHER_MAX_WORKERS", "not-a-number")
    with pytest.raises(windows_config.ConfigError):
        windows_config.load_config()


def test_use_engine_as_tool1_parses_truthy_values(monkeypatch):
    for truthy in ("1", "true", "True", "yes", "on"):
        monkeypatch.setenv("USE_ENGINE_AS_TOOL1", truthy)
        assert windows_config.load_config().use_engine_as_tool1 is True
    for falsy in ("0", "false", "no", "off", ""):
        monkeypatch.setenv("USE_ENGINE_AS_TOOL1", falsy)
        assert windows_config.load_config().use_engine_as_tool1 is False
