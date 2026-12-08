"""
Orlint Verification Engine -- Windows-side HTTP client.

Calls OUR Engine's /api/v1/verify (ARCHITECTURE.md SS6's one canonical
contract), never Reacher's API directly -- the whole point of the Engine
layer is that Windows never knows Reacher exists (SS2's one hard rule).

Retry ownership (SS6, fixed there after implementation review): this client
does NOT retry. The Engine owns all retries against Reacher per
ENGINE_MAX_RETRIES. One call, one timeout (DISPATCHER_TIMEOUT_SECONDS), and
a failure is logged as a failure -- retrying at both hops would multiply
the real number of Reacher calls beyond what either config value implies.

latency_ms note (SS8): the Windows-measured end-to-end latency this client
records is the primary figure (request-sent to response-received, includes
network transit); the Engine's own self-measured latency_ms arrives inside
the response body and is kept alongside for comparison, not replaced.

stdlib urllib, deliberately -- the Windows side has no httpx/requests
dependency today (requirements.txt: dotenv + pytest only), and one POST
with a timeout doesn't justify adding one ("no unnecessary infrastructure"
applies to dependencies too, same reasoning as logging_config.py).
"""
from __future__ import annotations

import http.client
import json
import socket
import time
import urllib.error
import urllib.request
from typing import Any


class EngineClientError(RuntimeError):
    """Any failure to get a valid NormalizedResult back from the Engine:
    network error, timeout, non-200 status, or a malformed body. The
    dispatcher marks the request 'failed' -- it does not retry (SS6)."""


class EngineClient:
    def __init__(self, engine_hostname: str, api_key: str, timeout_seconds: int) -> None:
        # ENGINE_HOSTNAME is a bare hostname in production (https assumed --
        # SS9: "never an IP"); Sprint 4 runs against the local Docker stack,
        # so an explicit http://localhost:8000 is accepted as-is. The scheme
        # check, not an IP check, is what decides -- production cutover
        # (Sprint 6) is a config change only, per the roadmap.
        if engine_hostname.startswith("http://"):
            # Found by the production-validation audit: previously ANY
            # explicit http:// prefix was accepted as-is. Sprint 4's local
            # value (http://localhost:8000) needs this; a real production
            # hostname does not. Without this guard, if a Sprint 6 cutover
            # edit ever repoints ENGINE_HOSTNAME at the real VPS but leaves
            # the http:// prefix in place (a plausible partial edit), the
            # real ORLINT_API_KEY and every email would go out in
            # cleartext with zero error raised -- flagged as a known risk
            # in the Sprint 5 go/no-go report, confirmed still open by this
            # audit, fixed now rather than left for Sprint 6 to trip over.
            host_only = engine_hostname[len("http://"):].split("/", 1)[0].split(":", 1)[0]
            if host_only not in ("localhost", "127.0.0.1"):
                raise ValueError(
                    f"ENGINE_HOSTNAME={engine_hostname!r} uses http:// against a "
                    "non-loopback host -- refusing to send ORLINT_API_KEY in "
                    "cleartext. Use https:// (or a bare hostname, which defaults "
                    "to https://) for any real Engine deployment."
                )
            base = engine_hostname
        elif engine_hostname.startswith("https://"):
            base = engine_hostname
        else:
            base = f"https://{engine_hostname}"
        self._verify_url = base.rstrip("/") + "/api/v1/verify"
        self._api_key = api_key
        self._timeout = timeout_seconds

    def verify(self, email: str) -> tuple[dict[str, Any], int]:
        """One POST, no retries. Returns (normalized_result_dict,
        windows_latency_ms) or raises EngineClientError."""
        body = json.dumps({"email": email}).encode("utf-8")
        req = urllib.request.Request(
            self._verify_url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "X-Orlint-Key": self._api_key,
            },
            method="POST",
        )
        start = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            # Read the body for the error message but never assume its
            # shape -- same defensive rule providers/reacher.py applies to
            # Reacher's own responses (REACHER_TECHNICAL_REFERENCE.md SS8).
            detail = ""
            try:
                detail = e.read().decode("utf-8", errors="replace")[:500]
            except Exception:
                pass
            raise EngineClientError(f"Engine returned HTTP {e.code}: {detail}") from e
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            raise EngineClientError(f"network error calling Engine: {e}") from e
        except http.client.HTTPException as e:
            # A real, found-by-audit gap: a truncated or malformed HTTP
            # response (e.g. IncompleteRead if the connection drops mid-body)
            # raises http.client.HTTPException, which is NOT a subclass of
            # OSError/URLError -- it was previously uncaught here, meaning
            # it would propagate all the way through dispatcher.py's narrow
            # `except EngineClientError` and crash the ENTIRE batch run
            # instead of failing just this one row.
            raise EngineClientError(f"malformed HTTP response from Engine: {e}") from e
        windows_latency_ms = int((time.monotonic() - start) * 1000)

        try:
            result = json.loads(raw)
        except ValueError as e:
            raise EngineClientError(f"malformed JSON from Engine: {raw[:200]!r}") from e
        if not isinstance(result, dict) or "email" not in result or "quality" not in result:
            raise EngineClientError(f"unexpected response shape from Engine: {result!r}")
        return result, windows_latency_ms

    def check_health(self, timeout_seconds: float = 5.0) -> dict[str, Any]:
        """One GET to /healthz (main.py's real endpoint) -- a lightweight,
        independent probe distinct from verify()'s per-email calls. Added
        for the runtime-resilience watchdog (windows/watchdog.py): it needs
        to detect "the Engine itself is unreachable" proactively, not only
        infer it after a pile of per-row EngineClientErrors have already
        accumulated one slow timeout at a time.

        Deliberately never raises -- a health probe that can itself fail
        ungracefully defeats its own purpose. Every failure mode is folded
        into the returned dict instead:
          reachable: bool -- got any HTTP response at all (2xx or 503)
          reacher_reachable: bool | None -- from the response body, if reached
          error_kind: None | "dns" | "network" | "timeout" | "malformed" | "unknown"
          error: str | None -- human-readable detail
        """
        healthz_url = self._verify_url.rsplit("/api/v1/verify", 1)[0] + "/healthz"
        req = urllib.request.Request(
            healthz_url, headers={"X-Orlint-Key": self._api_key}, method="GET"
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
                body = json.loads(resp.read())
            return {
                "reachable": True,
                "reacher_reachable": body.get("reacher_reachable"),
                "error_kind": None,
                "error": None,
            }
        except urllib.error.HTTPError as e:
            # 503 with a real, well-formed body still means "reachable" --
            # main.py returns 503 (not a connection failure) when config
            # loaded but Reacher itself is unreachable. Malformed/unreadable
            # body on any HTTP status falls through to error_kind="malformed".
            try:
                body = json.loads(e.read())
                return {
                    "reachable": True,
                    "reacher_reachable": body.get("reacher_reachable", False),
                    "error_kind": None,
                    "error": f"HTTP {e.code}",
                }
            except Exception:
                return {
                    "reachable": True, "reacher_reachable": None,
                    "error_kind": "malformed", "error": f"HTTP {e.code}, unparseable body",
                }
        except urllib.error.URLError as e:
            # urlopen wraps a real DNS failure in URLError.reason as a
            # socket.gaierror -- distinguished here so the watchdog's
            # diagnosis text can say "DNS failure" rather than a generic
            # "network error", matching what the operator's own requirements
            # explicitly asked to be able to name.
            kind = "dns" if isinstance(e.reason, socket.gaierror) else "network"
            return {"reachable": False, "reacher_reachable": None, "error_kind": kind, "error": str(e)}
        except socket.gaierror as e:
            return {"reachable": False, "reacher_reachable": None, "error_kind": "dns", "error": str(e)}
        except (OSError, TimeoutError) as e:
            kind = "timeout" if isinstance(e, TimeoutError) else "network"
            return {"reachable": False, "reacher_reachable": None, "error_kind": kind, "error": str(e)}
        except Exception as e:
            return {
                "reachable": False, "reacher_reachable": None,
                "error_kind": "unknown", "error": f"{type(e).__name__}: {e}",
            }
