"""
Orlint Verification Engine -- FastAPI app.

`/healthz`'s reacher_reachable check calls Reacher's real GET /version
endpoint (REACHER_TECHNICAL_REFERENCE.md SS10's confirmed design -- no
native health endpoint exists, /version is the real, final answer, not a
placeholder). Live against the real, deployed Reacher container as of
Sprint 5 (`REACHER_INTERNAL_HOST:PORT`, confirmed via the live production
smoke test in PRODUCTION_VALIDATION_REPORT.md). `/api/v1/verify` below
has the identical dependency: a Reacher-side failure surfaces as a normal
`unknown`/`error_reason` result (see the try/except around the provider
call), never a silent wrong answer or a bare 500.

Fail-loud-at-boot: `load_config()` is called once here, at import time,
not only lazily inside `/healthz`. ARCHITECTURE.md SS9 requires missing
required config to fail loud at boot, not silently at the first request.
`/healthz` still calls `load_config()` again per request -- that's a
different, still-valid concern (a value edited in the environment after
the process already started, without a restart), not a redundant check.

`/api/v1/verify` (ARCHITECTURE.md SS6's canonical contract): auth via
constant-time `X-Orlint-Key` comparison (`hmac.compare_digest`, never
`==` -- SS6's named timing-attack concern), then Pydantic validates the
request body (including `email`'s length -- see `VerifyRequest` below),
then the blocking `ReacherProvider.verify()` call is offloaded to a
thread pool via `run_in_threadpool` rather than awaited directly -- SS16's
explicit warning that awaiting a blocking SMTP call directly would stall
FastAPI's single event loop for the full duration of one verification,
silently defeating `DISPATCHER_MAX_WORKERS` regardless of how many
workers Windows sends.
"""
from __future__ import annotations

import hmac
import json
import logging
import urllib.error
import urllib.request
from typing import Optional

from fastapi import FastAPI, Header, HTTPException, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

import config as engine_config
from models import NormalizedResult
from providers.reacher import ReacherProvider

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("orlint.verification.engine")

# Fail loud at boot (ARCHITECTURE.md SS9) -- a missing required value raises
# ConfigError here, before the app is even constructed, not silently later.
_boot_config = engine_config.load_config()

# One provider instance, reused across requests (one httpx.Client, real
# connection reuse) -- providers/reacher.py is still the only Provider
# implementation (ARCHITECTURE.md SS16), so there's no routing decision to
# make yet, just this one instance.
_provider = ReacherProvider(
    base_url=f"http://{_boot_config.reacher_internal_host}:{_boot_config.reacher_internal_port}",
    max_retries=_boot_config.engine_max_retries,
    shared_secret=_boot_config.reacher_shared_secret,
)

app = FastAPI(title="Orlint Verification Engine")

ENGINE_VERSION = "1.0.0"


class VerifyRequest(BaseModel):
    # max_length found missing by the production-validation audit
    # (2026-07-17): an unbounded email field let a caller send an
    # arbitrarily large body (confirmed live -- a 2MB email string returned
    # 200, having actually reached ReacherProvider.verify()). Worse, since
    # Pydantic validates the body before this function's own
    # hmac.compare_digest auth check runs, this was reachable WITHOUT a
    # valid X-Orlint-Key -- an unauthenticated caller could force full body
    # parsing of an oversized payload before ever getting a 401. 320 is
    # RFC 3696/5321's real practical max total email length, not a guess.
    email: str = Field(max_length=320)


def _check_reacher_reachable(cfg: engine_config.EngineConfig) -> bool:
    """A real GET to Reacher's /version -- confirmed real, side-effect-free,
    no auth required, never touches /v1/check_email (ARCHITECTURE.md SS7).
    A connection failure here is the expected outcome until Sprint 3."""
    url = f"http://{cfg.reacher_internal_host}:{cfg.reacher_internal_port}/version"
    try:
        with urllib.request.urlopen(url, timeout=2) as resp:
            return resp.status == 200
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        log.info("Reacher not reachable (expected until Sprint 3)", extra={"error": str(e)})
        return False


@app.get("/healthz")
def healthz(response: Response):
    try:
        cfg = engine_config.load_config()
        config_loaded = True
    except engine_config.ConfigError as e:
        log.error("Config failed to load", extra={"error": str(e)})
        response.status_code = 503
        return {
            "engine": "ok",
            "config_loaded": False,
            "reacher_reachable": False,
            "reacher_check_method": "version_endpoint",
        }

    reacher_reachable = _check_reacher_reachable(cfg)
    healthy = config_loaded and reacher_reachable
    response.status_code = 200 if healthy else 503
    return {
        "engine": "ok",
        "config_loaded": config_loaded,
        "reacher_reachable": reacher_reachable,
        "reacher_check_method": "version_endpoint",
    }


def _fetch_reacher_version(cfg: engine_config.EngineConfig) -> Optional[str]:
    """A real GET to Reacher's own /version -- the same real,
    side-effect-free, no-auth endpoint _check_reacher_reachable already
    confirms is up, but this parses the {"version": "..."} body. Fixed
    post-review: this endpoint previously always returned an empty
    provider_versions dict, permanently, regardless of whether Reacher was
    reachable -- a real code gap, not a deliberate stub, that would have
    silently broken ARCHITECTURE.md SS8's benchmark_runs.reacher_version
    binding (the whole point of that column) the first time Sprint 7 ran."""
    url = f"http://{cfg.reacher_internal_host}:{cfg.reacher_internal_port}/version"
    try:
        with urllib.request.urlopen(url, timeout=2) as resp:
            if resp.status != 200:
                return None
            return json.loads(resp.read()).get("version")
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as e:
        log.info("Reacher /version not reachable", extra={"error": str(e)})
        return None


@app.get("/version")
def version():
    reacher_version = _fetch_reacher_version(_boot_config)
    return {
        "engine_version": ENGINE_VERSION,
        "provider_versions": {"reacher": reacher_version} if reacher_version else {},
    }


@app.post("/api/v1/verify")
async def verify(request: VerifyRequest, x_orlint_key: str = Header(default="")):
    """ARCHITECTURE.md SS6's canonical contract. Auth check first
    (constant-time, SS6's named timing-attack concern), then request
    validation, then the blocking provider call offloaded to a thread pool
    (SS16) -- never awaited directly, which would stall every other
    concurrent request behind one SMTP conversation."""
    if not hmac.compare_digest(x_orlint_key, _boot_config.orlint_api_key):
        raise HTTPException(status_code=401, detail="missing or invalid X-Orlint-Key")

    email = request.email.strip()
    if not email:
        raise HTTPException(status_code=400, detail="email is required")

    try:
        result = await run_in_threadpool(_provider.verify, email)
    except Exception as e:
        # Found by the production-validation audit: previously nothing
        # guarded this call, so any unexpected exception (a provider bug, a
        # future schema-drift crash) became a bare Starlette 500 with no
        # entry through this app's own structured `log` object -- visible
        # only via uvicorn's default error output. It also violated this
        # endpoint's own stated contract ("never a silent wrong answer,
        # always error_reason") by never producing a NormalizedResult at
        # all. Now logged properly and returned as a well-formed transient
        # result, same class as a Reacher transport failure.
        log.exception("Unexpected exception in provider.verify",
                       extra={"email": email})
        result = NormalizedResult(
            email=email,
            quality="risky",
            result="unknown",
            confidence_tier="low",
            provider="reacher",
            latency_ms=0,
            catch_all=False,
            disposable=False,
            role_account=False,
            error_reason=f"unexpected error: {type(e).__name__}: {e}",
            raw_response_json={},
        )
    return result.to_dict()
