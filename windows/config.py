"""
Orlint Verification Engine -- Windows-side configuration.

Loads windows/.env (ARCHITECTURE.md v3 SS9's Windows-side block). Fails
loud at import/load time if a required value is missing or empty -- the
same "fail loud at boot, not silently at the first real request" rule
ARCHITECTURE.md SS9 states for the Engine side applies here too.

Only VERIFICATION_DB is actually load-bearing for Sprint 1's scope (SQLite
init). The rest of ARCHITECTURE.md's documented windows/.env surface is
loaded now anyway, not deferred sprint-by-sprint -- it's already fully
specified (not speculative), and re-touching this file for every later
sprint's trivial config addition would be more churn than reading five
extra lines now.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / ".env")
except ImportError:
    pass


class ConfigError(RuntimeError):
    """Raised when a required config value is missing or empty."""


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(
            f"{name} is required (windows/.env) and was missing or empty."
        )
    return value


def _optional(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _optional_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as e:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from e


def _optional_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as e:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from e


def _optional_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class WindowsConfig:
    verification_db: Path
    engine_hostname: str
    orlint_api_key: str
    dispatcher_timeout_seconds: int
    dispatcher_max_workers: int
    use_engine_as_tool1: bool
    retry_delay_seconds: int
    watchdog_enabled: bool
    watchdog_poll_interval_seconds: float
    watchdog_stall_seconds: float
    watchdog_error_rate_threshold_pct: int
    watchdog_error_rate_min_samples: int
    watchdog_recovery_attempts: int
    watchdog_recovery_backoff_seconds: float
    watchdog_max_recovery_seconds: float
    watchdog_disk_free_mb_threshold: float
    watchdog_rss_mb_threshold: float
    watchdog_handle_count_threshold: int
    watchdog_unexpected_exception_threshold: int
    watchdog_consecutive_unhealthy_threshold: int


def load_config(require_engine_settings: bool = False) -> WindowsConfig:
    """require_engine_settings=False (Sprint 1's default): only the
    database path is required, since nothing this sprint talks to the
    Engine yet. Sprint 4's dispatcher.py should call this with
    require_engine_settings=True once ENGINE_HOSTNAME/ORLINT_API_KEY are
    actually load-bearing."""
    db_path_raw = _optional("VERIFICATION_DB", "runs/verification.db")
    db_path = (Path(__file__).parent.parent / db_path_raw).resolve() \
        if not Path(db_path_raw).is_absolute() else Path(db_path_raw)

    if require_engine_settings:
        engine_hostname = _required("ENGINE_HOSTNAME")
        orlint_api_key = _required("ORLINT_API_KEY")
    else:
        engine_hostname = _optional("ENGINE_HOSTNAME")
        orlint_api_key = _optional("ORLINT_API_KEY")

    return WindowsConfig(
        verification_db=db_path,
        engine_hostname=engine_hostname,
        orlint_api_key=orlint_api_key,
        dispatcher_timeout_seconds=_optional_int("DISPATCHER_TIMEOUT_SECONDS", 8),
        dispatcher_max_workers=_optional_int("DISPATCHER_MAX_WORKERS", 20),
        use_engine_as_tool1=_optional_bool("USE_ENGINE_AS_TOOL1", False),
        # Deferred exactly-once retry queue: how long a temporary/unknown
        # result waits before its one allowed re-attempt. 900s (15min) is
        # long enough for a real transient SMTP condition (greylisting,
        # a target server's brief outage) to plausibly clear, without
        # requiring an operator to babysit a long-running wait.
        retry_delay_seconds=_optional_int("RETRY_DELAY_SECONDS", 900),
        # Runtime-resilience watchdog (windows/watchdog.py), added
        # 2026-07-17 per an explicit operator request for the batch
        # dispatcher to self-monitor and self-recover during a run. Every
        # threshold below has a real default so no .env edit is required --
        # override only if a real batch's own scale genuinely needs it.
        watchdog_enabled=_optional_bool("WATCHDOG_ENABLED", True),
        watchdog_poll_interval_seconds=_optional_float("WATCHDOG_POLL_INTERVAL_SECONDS", 15),
        # 300s: comfortably above one full DISPATCHER_TIMEOUT_SECONDS(120)-
        # bound worst-case single call, so a stall alert means "the batch
        # truly stopped making progress," not "one row is still in flight."
        watchdog_stall_seconds=_optional_float("WATCHDOG_STALL_SECONDS", 300),
        watchdog_error_rate_threshold_pct=_optional_int("WATCHDOG_ERROR_RATE_THRESHOLD_PCT", 50),
        watchdog_error_rate_min_samples=_optional_int("WATCHDOG_ERROR_RATE_MIN_SAMPLES", 10),
        watchdog_recovery_attempts=_optional_int("WATCHDOG_RECOVERY_ATTEMPTS", 3),
        watchdog_recovery_backoff_seconds=_optional_float("WATCHDOG_RECOVERY_BACKOFF_SECONDS", 30),
        watchdog_max_recovery_seconds=_optional_float("WATCHDOG_MAX_RECOVERY_SECONDS", 300),
        watchdog_disk_free_mb_threshold=_optional_float("WATCHDOG_DISK_FREE_MB_THRESHOLD", 500),
        # 1024MB: this is a single-threaded-I/O Python process with no
        # local Chrome/browser work (that's all server-side) -- real
        # observed footprint is tens of MB, so this is a generous ceiling
        # meant to catch a genuine runaway, not a tight production budget.
        watchdog_rss_mb_threshold=_optional_float("WATCHDOG_RSS_MB_THRESHOLD", 1024),
        watchdog_handle_count_threshold=_optional_int("WATCHDOG_HANDLE_COUNT_THRESHOLD", 2000),
        # Unexpected exceptions (dispatcher.py's own catch-all, distinct
        # from EngineClientError) are a code-level red flag, not transient
        # noise -- per that function's own existing comment, they "deserve
        # investigation rather than an automatic second attempt." A count,
        # not a rate: even 3 in an otherwise-huge clean batch is worth
        # stopping for, not just diluting into a rolling percentage.
        watchdog_unexpected_exception_threshold=_optional_int("WATCHDOG_UNEXPECTED_EXCEPTION_THRESHOLD", 3),
        # Require 2 consecutive unhealthy /healthz probes (not 1) before
        # treating the Engine as actually down -- avoids pausing a whole
        # batch over one flaky health check.
        watchdog_consecutive_unhealthy_threshold=_optional_int("WATCHDOG_CONSECUTIVE_UNHEALTHY_THRESHOLD", 2),
    )


if __name__ == "__main__":
    cfg = load_config()
    print(f"VERIFICATION_DB: {cfg.verification_db}")
    print(f"ENGINE_HOSTNAME: {cfg.engine_hostname or '(not set)'}")
    print(f"DISPATCHER_MAX_WORKERS: {cfg.dispatcher_max_workers}")
    print(f"USE_ENGINE_AS_TOOL1: {cfg.use_engine_as_tool1}")
