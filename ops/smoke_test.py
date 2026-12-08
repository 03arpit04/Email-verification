"""Post-deployment smoke test -- run INSIDE the engine container via
docker exec, right after a redeploy. Confirms health, version, and one
real end-to-end call per category, plus the two black-box edge cases
fixed in the production-validation pass (oversized email, malformed
JSON) -- these must show the NEW fixed behavior, not the old one."""
import json
import os
import urllib.error
import urllib.request

KEY = open("/tmp/api_key").read().strip() if os.path.exists("/tmp/api_key") else os.environ["ORLINT_API_KEY"]
BASE = "http://localhost:8000"


def call(path, method="GET", body=None, headers=None, expect_json=True):
    h = {"Content-Type": "application/json"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(
        BASE + path,
        data=body,
        headers=h,
        method=method,
    )
    try:
        r = urllib.request.urlopen(req, timeout=30)
        raw = r.read()
        return r.status, (json.loads(raw) if expect_json else raw)
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, (json.loads(raw) if raw and expect_json else raw)


def check(label, cond, detail=""):
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {label} {detail}")
    return cond


def main():
    results = []

    status, body = call("/healthz")
    results.append(check("healthz returns 200", status == 200, str(body)))
    results.append(check("healthz reacher_reachable=true", body.get("reacher_reachable") is True))

    status, body = call("/version")
    results.append(check("version endpoint reachable", status == 200, str(body)))
    results.append(check("engine_version is 1.0.0 (confirms new code deployed)",
                          body.get("engine_version") == "1.0.0", str(body)))
    results.append(check("provider_versions.reacher populated",
                          bool(body.get("provider_versions", {}).get("reacher"))))

    cases = [
        ("valid corporate domain", "smoketest@gray.com"),
        ("disposable domain", "smoketest@mailinator.com"),
        ("nonexistent domain", "smoketest@thisdomaindoesnotexist-orlint-smoke-2026.com"),
        ("role-based address", "admin@ampacet.com"),
    ]
    for label, email in cases:
        status, body = call(
            "/api/v1/verify", "POST",
            body=json.dumps({"email": email}).encode(),
            headers={"X-Orlint-Key": KEY},
        )
        results.append(check(f"verify: {label}", status == 200 and "quality" in body,
                              f"status={status} body={body}"))

    # Fix #6 regression: oversized email must now be REJECTED (422), not
    # silently processed (the pre-fix behavior confirmed live during the
    # audit).
    status, body = call(
        "/api/v1/verify", "POST",
        body=json.dumps({"email": "a" * 400 + "@example.com"}).encode(),
        headers={"X-Orlint-Key": KEY},
    )
    results.append(check("oversized email now rejected with 422 (fix #6)", status == 422, f"status={status}"))

    # Auth ordering: this should reject BEFORE even validating the body
    # shape issue above would be masked by -- confirm 401 still works.
    status, body = call(
        "/api/v1/verify", "POST",
        body=json.dumps({"email": "smoketest@gray.com"}).encode(),
        headers={"X-Orlint-Key": "deliberately-wrong-key"},
    )
    results.append(check("wrong key still rejected with 401", status == 401, f"status={status}"))

    # Malformed JSON must not crash the container.
    status, body = call(
        "/api/v1/verify", "POST",
        body=b"{not valid json",
        headers={"X-Orlint-Key": KEY},
    )
    results.append(check("malformed JSON returns 422, not 500", status == 422, f"status={status}"))

    total = len(results)
    passed = sum(1 for r in results if r)
    print(f"\n{passed}/{total} checks passed")
    if passed != total:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
