"""Bounded, safe benchmark driver -- run INSIDE the engine container via
docker exec. Fires N real verification calls at a given concurrency level
against a small, curated, already-tested-this-session domain set (no new
prospect data, no attempt to exceed this box's real capacity)."""
import concurrent.futures
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.request

KEY = open("/tmp/api_key").read().strip() if os.path.exists("/tmp/api_key") else os.environ["ORLINT_API_KEY"]

DOMAINS = [
    ("gmail.com", "valid-smtp"),
    ("microsoft.com", "valid-smtp"),
    ("gray.com", "corporate-real"),
    ("ampacet.com", "corporate-real"),
    ("mailinator.com", "disposable"),
    ("thisdomaindoesnotexist-orlint-bench-2026.com", "invalid"),
]
ROLE_LOCALS = ["admin", "support", "info"]


def make_email(i):
    domain, category = DOMAINS[i % len(DOMAINS)]
    if i % 9 == 0:
        local = ROLE_LOCALS[i % len(ROLE_LOCALS)]
        category = "role-based"
    else:
        local = f"benchprobe{i}"
    return f"{local}@{domain}", category


def one_call(i):
    email, category = make_email(i)
    body = json.dumps({"email": email}).encode()
    req = urllib.request.Request(
        "http://localhost:8000/api/v1/verify",
        data=body,
        headers={"Content-Type": "application/json", "X-Orlint-Key": KEY},
        method="POST",
    )
    start = time.monotonic()
    try:
        r = urllib.request.urlopen(req, timeout=45)
        elapsed = time.monotonic() - start
        result = json.loads(r.read())
        return {"ok": True, "elapsed": elapsed, "category": category,
                "quality": result.get("quality"), "result": result.get("result"),
                "error_reason": result.get("error_reason")}
    except urllib.error.HTTPError as e:
        elapsed = time.monotonic() - start
        return {"ok": False, "elapsed": elapsed, "category": category,
                "error": f"HTTP{e.code}"}
    except Exception as e:
        elapsed = time.monotonic() - start
        return {"ok": False, "elapsed": elapsed, "category": category,
                "error": f"{type(e).__name__}: {e}"}


def run(concurrency, total):
    t0 = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        results = list(pool.map(one_call, range(total)))
    wall = time.monotonic() - t0

    latencies = [r["elapsed"] for r in results]
    latencies_sorted = sorted(latencies)
    n = len(latencies_sorted)
    def pct(p):
        idx = min(int(n * p), n - 1)
        return latencies_sorted[idx]

    errors = [r for r in results if not r["ok"]]
    timeouts = [r for r in errors if "Timeout" in r.get("error", "") or "timed out" in r.get("error", "").lower()]

    summary = {
        "concurrency": concurrency,
        "total_requests": total,
        "wall_seconds": round(wall, 2),
        "throughput_per_min": round(total / wall * 60, 1),
        "avg_latency_s": round(statistics.mean(latencies), 3),
        "p50_s": round(pct(0.50), 3),
        "p95_s": round(pct(0.95), 3),
        "p99_s": round(pct(0.99), 3),
        "max_s": round(max(latencies), 3),
        "error_count": len(errors),
        "error_rate_pct": round(len(errors) / total * 100, 1),
        "timeout_count": len(timeouts),
        "errors_detail": [e.get("error") for e in errors][:10],
        "outcomes_by_category": {},
    }
    by_cat = {}
    for r in results:
        cat = r["category"]
        by_cat.setdefault(cat, {"count": 0, "qualities": {}})
        by_cat[cat]["count"] += 1
        if r["ok"]:
            q = r.get("quality", "?")
            by_cat[cat]["qualities"][q] = by_cat[cat]["qualities"].get(q, 0) + 1
    summary["outcomes_by_category"] = by_cat
    return summary


if __name__ == "__main__":
    concurrency = int(sys.argv[1])
    total = int(sys.argv[2]) if len(sys.argv) > 2 else concurrency * 3
    print(json.dumps(run(concurrency, total), indent=2))
