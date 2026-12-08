"""
Orlint Verification Engine -- SQLite -> Tool-1 CSV projection.

A READ-ONLY projection (roadmap's one philosophy: SQLite is the system of
record, CSV is temporary, derived, never independently written). Reads
status='done' rows for a batch and writes the exact CSV shape the existing
pipeline's stage5c_cascade_verify.py already consumes -- that file is not
being changed to accommodate us (ARCHITECTURE.md SS1).

The target shape, confirmed against a REAL 4,000+-row Tool-1 export
(runs/regulatory_daily_2026-07-13_epa/verifier_export.csv), not the docs:

    email,quality,result,resultcode,subresult,free,role,didyoumean,error

with the real value vocabulary observed there:
    good, ok        -> resultcode 1, subresult ok
    risky,catch_all -> resultcode 2, subresult ok
    risky,unknown   -> resultcode 3, subresult in {greylisted, timeout,
                        ip_blocked, connection_refused,
                        mail_service_unavailable, unknown}
    bad,  invalid   -> resultcode 6, subresult in {no_mailbox, dns_error,
                        unknown, ...}

What stage5c actually reads is email/quality/result/subresult
(classify_tool1_row) -- resultcode/free/role/didyoumean/error are carried
for byte-shape compatibility and human diffing, not consumed logic.

subresult mapping from a NormalizedResult: we don't get Tool-1's exact
subresult taxonomy from Reacher, so this projection derives the nearest
honest value: 'ok' for ok/catch_all, 'unknown' for unknown (which is in
stage5c's TRANSIENT_SUBRESULTS set, so unknowns stay retry-worthy/escalate
exactly as they do today), and for invalid: 'dns_error' when MX lookup
found no mail server, else 'no_mailbox'. This mapping is part of what
Sprint 9's side-by-side diff exists to validate for real.
"""
from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import config as windows_config
import db

FIELDNAMES = [
    "email", "quality", "result", "resultcode", "subresult",
    "free", "role", "didyoumean", "error",
]

_RESULTCODE = {"ok": "1", "catch_all": "2", "unknown": "3", "invalid": "6"}


def _subresult(result: str, raw: dict[str, Any]) -> str:
    if result in ("ok", "catch_all"):
        return "ok"
    if result == "invalid":
        # no-MX-record domains are a different real condition than a
        # rejected mailbox, and the real Tool-1 export distinguishes them too
        mx = raw.get("mx") or {}
        if not mx.get("accepts_mail", True):
            return "dns_error"
        return "no_mailbox"
    # "unknown", or anything unrecognized (schema drift, an Engine bug, an
    # empty string) -- treat as transient, in stage5c's TRANSIENT_SUBRESULTS,
    # never as a final "invalid" verdict. Fixed post-QA-review: an earlier
    # version fell through to the invalid/dns_error/no_mailbox branch for
    # ANY value that wasn't exactly "ok"/"catch_all"/"unknown", silently
    # dropping a possibly-good address the same way confidence.py's
    # now-fixed unknown->bad bug did, one file over. stage5c_cascade_verify
    # .py's own classify_tool1_row() applies the identical "unrecognized ->
    # retry-worthy, never silently drop" rule for the same reason.
    return "unknown"


_FORMULA_TRIGGER_CHARS = ("=", "+", "-", "@")


def _csv_safe(value: str) -> str:
    """Found by the production-validation audit (OWASP CSV/formula
    injection): email/didyoumean/error all ultimately trace back to
    operator-uncontrolled upstream input (a scraped contact page, a
    poisoned lead source) with nothing between that input and this CSV
    write. A value starting with =/+/-/@ is interpreted as a formula by
    Excel/Sheets the moment the operator opens the export -- e.g.
    `=HYPERLINK("http://evil/x","c")@gmail.com` as an ingested "email".
    Prefixing a single quote is the standard mitigation: spreadsheet apps
    render it as a literal leading character, not a formula, and
    stage5c_cascade_verify.py's own consumption of this CSV (email/quality/
    result/subresult only) is unaffected since it never sees this quote."""
    if value and value[0] in _FORMULA_TRIGGER_CHARS:
        return "'" + value
    return value


def _row_from_verification(v: sqlite3.Row) -> dict[str, str]:
    try:
        raw = json.loads(v["raw_response_json"] or "{}")
    except ValueError:
        raw = {}
    misc = raw.get("misc") or {}
    syntax = raw.get("syntax") or {}
    result = v["result"] or "unknown"
    return {
        "email": _csv_safe(v["email"]),
        "quality": v["quality"] or "",
        "result": result,
        "resultcode": _RESULTCODE.get(result, ""),
        "subresult": _subresult(result, raw),
        # Real export writes Python-style True/False capitalization
        "free": str(bool(misc.get("is_b2c", False))),
        "role": str(bool(v["role_account"])),
        "didyoumean": _csv_safe(syntax.get("suggestion") or ""),
        "error": _csv_safe(v["error_reason"] or ""),
    }


def export_batch(
    conn: sqlite3.Connection, batch_id: str, out_path: Path
) -> int:
    """WHERE status='done' JOIN verifications -- the roadmap SS4 projection,
    exactly. Returns the number of rows written."""
    rows = conn.execute(
        "SELECT v.* FROM verification_requests r "
        "JOIN verifications v ON v.id = r.verification_id "
        "WHERE r.batch_id = ? AND r.status = 'done' ORDER BY r.id",
        (batch_id,),
    ).fetchall()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDNAMES)
        w.writeheader()
        for v in rows:
            w.writerow(_row_from_verification(v))
    return len(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Export a batch's done rows as a Tool-1-shaped CSV.")
    parser.add_argument("batch_id")
    parser.add_argument("out_path")
    args = parser.parse_args()

    cfg = windows_config.load_config()
    conn = db.connect(cfg.verification_db)
    n = export_batch(conn, args.batch_id, Path(args.out_path))
    print(f"Wrote {n} rows to {args.out_path}")
    if n == 0:
        print("WARNING: zero rows -- wrong batch_id, or nothing is 'done' yet", file=sys.stderr)
