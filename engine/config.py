"""
Orlint Verification Engine -- Engine-side (VPS) configuration.

Loads engine/.env (ARCHITECTURE.md v3 SS9's Engine-side block). Every
required value must be present and non-empty at import time -- this is
exactly what the `/healthz` endpoint's `config_loaded` field (SS7) reports,
so this module failing to import IS the "config not loaded" case, not a
separate check duplicating this logic.

REACHER_INTERNAL_HOST/PORT and ENGINE_MAX_RETRIES are read now even though
no Reacher provider exists until Sprint 3 -- same reasoning as the Windows
side's config.py: the full surface is already specified in ARCHITECTURE.md,
reading it now avoids touching this file again for a config addition that
isn't really new.

REACHER_SHARED_SECRET (Sprint 3 addition): the client side of Reacher's own
`RCH__HEADER_SECRET`/`x-reacher-secret` auth mechanism
(REACHER_TECHNICAL_REFERENCE.md SS4/SS5, confirmed from source). Optional
and empty by default -- matches Reacher's own default of no auth when
`RCH__HEADER_SECRET` is unset on the Reacher container itself. Must be set
to the same value as that container's `RCH__HEADER_SECRET` once it's ever
set, or every real verification call gets rejected.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

try:
    from dotenv import load_dotenv
    from pathlib import Path
    load_dotenv(Path(__file__).parent / ".env")
except ImportError:
    pass


class ConfigError(RuntimeError):
    """Raised when a required config value is missing or empty."""


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is required (engine/.env) and was missing or empty.")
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


@dataclass(frozen=True)
class EngineConfig:
    orlint_api_key: str
    reacher_internal_host: str
    reacher_internal_port: int
    engine_max_retries: int
    reacher_shared_secret: str


def load_config() -> EngineConfig:
    engine_max_retries = _optional_int("ENGINE_MAX_RETRIES", 2)
    if engine_max_retries < 0:
        # Found by the production-validation audit: a negative value here
        # silently made providers/reacher.py never call Reacher at all
        # (attempts <= 0), while /healthz kept reporting healthy since its
        # own reachability check bypasses this retry path entirely. Fail
        # loud at boot instead of accepting a value that produces a total,
        # invisible outage.
        raise ConfigError(f"ENGINE_MAX_RETRIES must be >= 0, got {engine_max_retries}")
    return EngineConfig(
        orlint_api_key=_required("ORLINT_API_KEY"),
        reacher_internal_host=_optional("REACHER_INTERNAL_HOST", "reacher"),
        reacher_internal_port=_optional_int("REACHER_INTERNAL_PORT", 8080),
        engine_max_retries=engine_max_retries,
        reacher_shared_secret=_optional("REACHER_SHARED_SECRET", ""),
    )
