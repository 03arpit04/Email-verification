"""
Orlint Verification Engine -- the Reacher provider.

The only concrete Provider (ARCHITECTURE.md SS16) implementation that
exists today. Calls Reacher's real POST /v1/check_email internally
(Docker-network-only, never exposed to the host per SS2), translates the
raw CheckEmailOutput JSON into a NormalizedResult via confidence.py +
catchall.py, and retains the raw JSON alongside the normalized fields
(SS6's `raw_response_json`).

Reacher's own auth (REACHER_TECHNICAL_REFERENCE.md SS4/SS5, confirmed from
source in Pre-Phase 1): `/v1/check_email` is protected by an exact-match
`x-reacher-secret` header IF `RCH__HEADER_SECRET` is set on the Reacher
container -- unset, the check is a no-op. `shared_secret` here is the
client side of that same mechanism; it must equal whatever `RCH__HEADER_SECRET`
the Reacher container was actually started with, or every real call gets
rejected. Empty string (the default) sends no header at all, matching
Reacher's own unprotected default -- fine for early local Docker Desktop
validation, not fine once anything is reachable beyond localhost.

Retry ownership (ARCHITECTURE.md SS6): the Engine owns all retries against
Reacher, per ENGINE_MAX_RETRIES -- engine_client.py on the Windows side
does not retry. Retries apply only to transient failures (network errors,
5xx) -- never to 429 (Reacher is explicitly telling us to back off, not
asking to be retried immediately) or 400 (a malformed request on our own
side, retrying an unchanged request would just fail identically).

Malformed-JSON defensive handling (REACHER_TECHNICAL_REFERENCE.md SS5/SS8):
a non-200 response is not guaranteed to have Reacher's own `{"error": ...}`
shape (warp's own rejection handling for malformed JSON has a different
shape) -- every error path here falls back to the raw response text rather
than assuming that key exists.

Exponential backoff between retries (added post-production-validation-audit,
2026-07-17): previously NONE existed -- a real, self-acknowledged gap. Base
0.5s, doubling per retry, capped at 10s -- deliberately small relative to
Reacher's own 30-45s SMTP timeout per attempt, since the point is to avoid
hammering a struggling Reacher/target-mailserver back-to-back, not to add
meaningful latency to the (already slow) unhappy path. Configurable via the
constructor so tests can zero it out and stay fast without disabling the
real behavior in production.
"""
from __future__ import annotations

import time
from typing import Any, Optional

import httpx

import confidence
from models import NormalizedResult

_RETRYABLE_STATUS = {500, 502, 503, 504}


class ReacherProvider:
    def __init__(
        self,
        base_url: str,
        max_retries: int,
        timeout_seconds: float = 45.0,
        client: Optional[httpx.Client] = None,
        shared_secret: str = "",
        retry_backoff_base: float = 0.5,
        retry_backoff_max: float = 10.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._max_retries = max_retries
        self._client = client or httpx.Client(timeout=timeout_seconds)
        self._shared_secret = shared_secret
        self._retry_backoff_base = retry_backoff_base
        self._retry_backoff_max = retry_backoff_max

    def verify(self, email: str) -> NormalizedResult:
        start = time.monotonic()
        raw, error_reason = self._call_with_retries(email)
        latency_ms = int((time.monotonic() - start) * 1000)

        if error_reason is not None:
            # A transport/HTTP failure between Engine and Reacher is a
            # TRANSIENT condition, same class as Reacher's own
            # is_reachable=="unknown" -- risky/unknown (retry-worthy,
            # escalation-eligible downstream), never "bad" (which the
            # existing pipeline treats as a final drop-this-address
            # verdict). Same reasoning as confidence.py's unknown branch.
            return NormalizedResult(
                email=email,
                quality="risky",
                result="unknown",
                confidence_tier="low",
                provider="reacher",
                latency_ms=latency_ms,
                catch_all=False,
                disposable=False,
                role_account=False,
                error_reason=error_reason,
                raw_response_json=raw or {},
            )

        return _translate(email, raw, latency_ms)

    def _call_with_retries(self, email: str) -> tuple[Optional[dict[str, Any]], Optional[str]]:
        # max(1, ...) found by the production-validation audit: a negative
        # ENGINE_MAX_RETRIES (typo, bad env value) previously made `attempts`
        # <=0, so `range(attempts)` never ran the loop body at all -- every
        # call would silently skip contacting Reacher entirely and fall
        # through to the final `return None, last_error or ...` line, always
        # "succeeding" at the HTTP level with a normal-shaped risky/unknown
        # result. Worse: /healthz's reachability check calls Reacher
        # directly, not through this method, so it would have kept
        # reporting healthy the whole time. Clamping here is defense in
        # depth; config.py also now rejects a negative value at load time.
        attempts = max(1, self._max_retries + 1)
        last_error: Optional[str] = None

        headers = {"x-reacher-secret": self._shared_secret} if self._shared_secret else {}

        for attempt in range(attempts):
            if attempt > 0:
                delay = min(self._retry_backoff_base * (2 ** (attempt - 1)), self._retry_backoff_max)
                if delay > 0:
                    time.sleep(delay)

            try:
                resp = self._client.post(
                    f"{self._base_url}/v1/check_email",
                    json={"to_email": email},
                    headers=headers,
                )
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last_error = f"network error calling Reacher: {e}"
                continue

            if resp.status_code == 200:
                try:
                    body = resp.json()
                except ValueError:
                    return {"raw_text": resp.text}, "malformed JSON response from Reacher"
                # Found by the production-validation audit: a 200 with
                # valid-but-non-object JSON (e.g. `[]`/`null`) previously
                # reached _translate()'s raw.get("misc") uncaught, raising
                # AttributeError. Reacher's real schema always returns an
                # object (confirmed from source), but this closes the same
                # "trust external shape" gap the ValueError branch above
                # already guards against, for consistency.
                if not isinstance(body, dict):
                    return {"raw_text": resp.text}, "non-object JSON response from Reacher"
                return body, None

            if resp.status_code in _RETRYABLE_STATUS:
                last_error = f"Reacher returned HTTP {resp.status_code}"
                continue

            # Non-retryable (400 bad request, 429 throttle, or anything
            # else unexpected) -- surface immediately, don't burn retries
            # on a request that will fail identically every time.
            body = _safe_error_body(resp)
            message = body.get("error", resp.text) if isinstance(body, dict) else resp.text
            return body if isinstance(body, dict) else {"raw_text": resp.text}, \
                f"Reacher returned HTTP {resp.status_code}: {message}"

        return None, last_error or "Reacher unreachable after retries"


def _safe_error_body(resp: httpx.Response) -> dict[str, Any]:
    try:
        return resp.json()
    except ValueError:
        return {"raw_text": resp.text}


def _translate(email: str, raw: dict[str, Any], latency_ms: int) -> NormalizedResult:
    misc = raw.get("misc") or {}
    smtp = raw.get("smtp") or {}
    is_reachable = raw.get("is_reachable", "unknown")

    # isinstance, not bool(x): found by audit -- bool() on a non-bool value
    # (e.g. a stringified "false" from a future Reacher schema drift) checks
    # Python truthiness, not the value's actual meaning -- bool("false") is
    # True, silently inverting the classification instead of erroring.
    # Reacher's real schema always returns real JSON booleans here
    # (confirmed from source), so this is defense in depth, matching the
    # module's own stated "never a silent wrong answer" rule.
    is_catch_all = smtp.get("is_catch_all") is True
    disposable = misc.get("is_disposable") is True
    role_account = misc.get("is_role_account") is True

    quality, result, confidence_tier = confidence.score(is_reachable, is_catch_all)
    # catchall.py's decide() is a separate, standalone decision (SS12) not
    # yet wired to any caller -- see catchall.py's own docstring for why
    # (SS6's response schema has no field for it). Not called here.

    return NormalizedResult(
        email=email,
        quality=quality,
        result=result,
        confidence_tier=confidence_tier,
        provider="reacher",
        latency_ms=latency_ms,
        catch_all=is_catch_all,
        disposable=disposable,
        role_account=role_account,
        error_reason=None,
        raw_response_json=raw,
    )
