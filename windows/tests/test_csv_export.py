"""Tests for windows/csv_export.py -- the read-only Tool-1 CSV projection.
The header and value vocabulary are asserted against what the REAL
historical Tool-1 export used (regulatory_daily_2026-07-13_epa/
verifier_export.csv) and what stage5c_cascade_verify.py's
classify_tool1_row() actually consumes."""
import csv
import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import csv_export  # noqa: E402
import db  # noqa: E402
import logger as result_logger  # noqa: E402


def _result(email, quality, result, raw=None, role=False, error=None):
    return {
        "email": email, "quality": quality, "result": result,
        "confidence_tier": "high", "provider": "reacher", "latency_ms": 10,
        "catch_all": result == "catch_all", "disposable": False,
        "role_account": role, "error_reason": error,
        "raw_response_json": raw or {},
    }


@pytest.fixture
def conn():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    os.remove(path)
    c = db.connect(Path(path))
    yield c
    c.close()
    try:
        os.remove(path)
    except PermissionError:
        pass


def _ingest_done(conn, batch_id, run_id, result_dict):
    rid = db.insert_request(conn, batch_id, result_dict["email"])
    result_logger.record_result(
        conn, rid, run_id, result_dict,
        windows_latency_ms=100, started_at="2026-07-17T00:00:00+00:00",
    )
    return rid


def test_export_matches_real_tool1_shape(conn, tmp_path):
    result_logger.start_run(conn, "r1", workers=1, timeout_seconds=120,
                            max_retries=0, git_commit="no-git")
    _ingest_done(conn, "b1", "r1", _result(
        "good@x.com", "good", "ok",
        raw={"misc": {"is_b2c": False}, "syntax": {"suggestion": None}},
    ))
    _ingest_done(conn, "b1", "r1", _result(
        "ca@x.com", "risky", "catch_all",
        raw={"misc": {"is_b2c": False}},
    ))
    _ingest_done(conn, "b1", "r1", _result(
        "unknown@x.com", "bad", "unknown", error="smtp timeout",
    ))
    _ingest_done(conn, "b1", "r1", _result(
        "nomx@x.com", "bad", "invalid",
        raw={"mx": {"accepts_mail": False}},
    ))
    _ingest_done(conn, "b1", "r1", _result(
        "nobody@x.com", "bad", "invalid",
        raw={"mx": {"accepts_mail": True},
             "misc": {"is_b2c": True},
             "syntax": {"suggestion": "nobody@gmail.com"}},
        role=True,
    ))
    # A failed request must NOT appear in the export
    failed_rid = db.insert_request(conn, "b1", "failed@x.com")
    result_logger.record_failure(conn, failed_rid)

    out = tmp_path / "export.csv"
    n = csv_export.export_batch(conn, "b1", out)
    assert n == 5

    with open(out, encoding="utf-8") as f:
        text_header = f.readline().rstrip("\n")
    # Byte-exact real Tool-1 header
    assert text_header == "email,quality,result,resultcode,subresult,free,role,didyoumean,error"

    with open(out, encoding="utf-8") as f:
        rows = {r["email"]: r for r in csv.DictReader(f)}

    assert rows["good@x.com"]["resultcode"] == "1"
    assert rows["good@x.com"]["subresult"] == "ok"
    assert rows["ca@x.com"]["resultcode"] == "2"
    assert rows["ca@x.com"]["subresult"] == "ok"
    # unknown stays in stage5c's TRANSIENT_SUBRESULTS -> escalation-eligible
    assert rows["unknown@x.com"]["resultcode"] == "3"
    assert rows["unknown@x.com"]["subresult"] == "unknown"
    assert rows["unknown@x.com"]["error"] == "smtp timeout"
    assert rows["nomx@x.com"]["resultcode"] == "6"
    assert rows["nomx@x.com"]["subresult"] == "dns_error"
    assert rows["nobody@x.com"]["subresult"] == "no_mailbox"
    assert rows["nobody@x.com"]["free"] == "True"
    assert rows["nobody@x.com"]["role"] == "True"
    assert rows["nobody@x.com"]["didyoumean"] == "nobody@gmail.com"
    assert "failed@x.com" not in rows


def test_rows_classify_like_real_tool1(conn, tmp_path):
    """Feed exported rows through the same decision logic stage5c uses
    (re-implemented minimally here -- importing stage5c itself would drag
    in contact_db and its .env requirements). quality+result+subresult is
    everything classify_tool1_row() reads."""
    result_logger.start_run(conn, "r1", workers=1, timeout_seconds=120,
                            max_retries=0, git_commit="no-git")
    _ingest_done(conn, "b1", "r1", _result("good@x.com", "good", "ok"))
    _ingest_done(conn, "b1", "r1", _result("ca@x.com", "risky", "catch_all"))
    _ingest_done(conn, "b1", "r1", _result("bad@x.com", "bad", "invalid"))
    _ingest_done(conn, "b1", "r1", _result("unk@x.com", "risky", "unknown"))

    out = tmp_path / "export.csv"
    csv_export.export_batch(conn, "b1", out)

    def classify(row):  # stage5c_cascade_verify.classify_tool1_row, verbatim logic
        quality, result, subresult = row["quality"], row["result"], row["subresult"]
        if quality == "good" and result == "ok":
            return "good"
        if quality == "bad":
            return "bad"
        if quality == "risky" and result == "catch_all":
            return "catch_all"
        return "transient"

    with open(out, encoding="utf-8") as f:
        classified = {r["email"]: classify(r) for r in csv.DictReader(f)}
    assert classified == {
        "good@x.com": "good",
        "ca@x.com": "catch_all",
        "bad@x.com": "bad",
        "unk@x.com": "transient",
    }


def test_unrecognized_result_value_maps_to_unknown_not_invalid(conn, tmp_path):
    """Regression test for a real bug found by QA review: _subresult()
    used to fall through to the invalid/no_mailbox branch for ANY value
    that wasn't exactly ok/catch_all/unknown -- schema drift or a future
    Engine change producing an unrecognized result string would silently
    mislabel a possibly-good address as a final "invalid" verdict instead
    of the honest, escalation-eligible "unknown"."""
    result_logger.start_run(conn, "r1", workers=1, timeout_seconds=120,
                            max_retries=0, git_commit="no-git")
    _ingest_done(conn, "b1", "r1", _result("drift@x.com", "risky", "some_future_value"))
    _ingest_done(conn, "b1", "r1", _result("blank@x.com", "", ""))

    out = tmp_path / "export.csv"
    csv_export.export_batch(conn, "b1", out)
    with open(out, encoding="utf-8") as f:
        rows = {r["email"]: r for r in csv.DictReader(f)}

    assert rows["drift@x.com"]["subresult"] == "unknown"
    assert rows["blank@x.com"]["subresult"] == "unknown"


def test_formula_injection_trigger_chars_are_escaped(conn, tmp_path):
    """Regression test, production-validation audit (OWASP CSV/formula
    injection): email/didyoumean/error trace back to operator-uncontrolled
    upstream input with nothing sanitizing it before this CSV write. A
    value starting with =/+/-/@ is interpreted as a formula by Excel/Sheets
    the moment the export is opened. A leading single-quote is the
    standard mitigation."""
    result_logger.start_run(conn, "r1", workers=1, timeout_seconds=120,
                            max_retries=0, git_commit="no-git")
    _ingest_done(conn, "b1", "r1", _result(
        '=HYPERLINK("http://evil/x","c")@gmail.com', "bad", "invalid",
        raw={"mx": {"accepts_mail": True},
             "syntax": {"suggestion": "=cmd|' /C calc'!A0"}},
        error="+1 some error",
    ))

    out = tmp_path / "export.csv"
    csv_export.export_batch(conn, "b1", out)
    with open(out, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    assert rows[0]["email"].startswith("'=")
    assert rows[0]["didyoumean"].startswith("'=")
    assert rows[0]["error"].startswith("'+")


def test_export_empty_batch_writes_header_only(conn, tmp_path):
    out = tmp_path / "empty.csv"
    n = csv_export.export_batch(conn, "no-such-batch", out)
    assert n == 0
    lines = out.read_text(encoding="utf-8").strip().splitlines()
    assert lines == ["email,quality,result,resultcode,subresult,free,role,didyoumean,error"]
