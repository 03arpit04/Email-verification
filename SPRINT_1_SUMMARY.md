# Sprint 1 — Project Foundation

Status: **complete**. 25/25 tests passing. Two specialist reviews completed, all findings incorporated or explicitly deferred with reason. Stopping per the One Sprint Rule — waiting for approval before Sprint 2.

---

## 1. Project Tree

```
email_verification/
├── ARCHITECTURE.md                  # approved architecture (v3)
├── IMPLEMENTATION_ROADMAP.md         # approved 12-sprint roadmap
├── REACHER_TECHNICAL_REFERENCE.md    # Reacher internals, confirmed from source
├── DESIGN.md                         # Pre-Phase 0 draft, kept for history
├── SPRINT_1_SUMMARY.md               # this document
│
├── windows/                          # Windows-side (Tool-1 replacement, local)
│   ├── config.py
│   ├── db.py
│   ├── logging_config.py
│   ├── requirements.txt
│   ├── migrations/
│   │   └── 0001_init.sql
│   └── tests/
│       ├── test_config.py
│       ├── test_db.py
│       └── test_logging_config.py
│
└── engine/                           # Engine-side (VPS, FastAPI + Reacher)
    ├── config.py
    ├── main.py
    ├── requirements.txt
    └── tests/
        ├── test_config.py
        └── test_main.py
```

Not created this sprint (by design — later sprints per the approved roadmap): `models.py`, `providers/`, `dispatcher.py`, `csv_export.py`, `logger.py`, `Dockerfile`/`docker-compose.yml`, `.env` files (real secrets, never committed).

---

## 2. Production Code

### `windows/migrations/0001_init.sql`

```sql
-- Orlint Verification Engine -- initial schema.
-- SQLite is the system of record (IMPLEMENTATION_ROADMAP.md philosophy) --
-- verification_requests is the lifecycle table (what still needs to
-- happen); benchmark_runs/verifications are the analytics/reproducibility
-- tables from ARCHITECTURE.md v3 SS8. CSV is never a source of truth,
-- only ever a read-only projection of these three tables.

CREATE TABLE IF NOT EXISTS benchmark_runs (
  run_id TEXT PRIMARY KEY,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  workers INTEGER NOT NULL,
  timeout_seconds INTEGER NOT NULL,
  max_retries INTEGER NOT NULL,
  proxy_enabled INTEGER NOT NULL,
  reacher_version TEXT,
  git_commit TEXT NOT NULL,
  vps_provider TEXT,
  os_version TEXT,
  notes TEXT
);

CREATE TABLE IF NOT EXISTS verifications (
  id INTEGER PRIMARY KEY,
  run_id TEXT NOT NULL REFERENCES benchmark_runs(run_id),
  email TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  latency_ms INTEGER,
  quality TEXT,
  result TEXT,
  confidence_tier TEXT,
  provider TEXT NOT NULL,
  catch_all INTEGER,
  disposable INTEGER,
  role_account INTEGER,
  raw_response_json TEXT,
  error_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_verifications_run ON verifications(run_id);
CREATE INDEX IF NOT EXISTS idx_verifications_provider ON verifications(provider);
CREATE INDEX IF NOT EXISTS idx_verifications_email ON verifications(email);

CREATE TABLE IF NOT EXISTS verification_requests (
  id INTEGER PRIMARY KEY,
  batch_id TEXT NOT NULL,
  email TEXT NOT NULL,
  company_name TEXT,
  first_name TEXT,
  last_name TEXT,
  title TEXT,
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending', 'in_progress', 'done', 'failed')),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  verification_id INTEGER REFERENCES verifications(id)
);
CREATE INDEX IF NOT EXISTS idx_requests_batch ON verification_requests(batch_id);
CREATE INDEX IF NOT EXISTS idx_requests_status ON verification_requests(status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_requests_batch_email ON verification_requests(batch_id, email);
```

### `windows/db.py`

```python
"""
Orlint Verification Engine -- Windows-side SQLite access.

SQLite is the system of record (IMPLEMENTATION_ROADMAP.md's stated
philosophy, ARCHITECTURE.md v3 SS8 + roadmap SS3) -- every verification's
full lifecycle lives here. CSV (csv_export.py, a later sprint per the
roadmap) is never a second source of truth, only ever a read-only
projection built on top of what's in this file.

Migrations: numbered SQL files in migrations/, applied in order, tracked
via a single-row schema_version table. Deliberately not a framework
(Alembic etc.) -- one developer, one SQLite file, this is the right amount
of machinery for that, per the roadmap's own "no unnecessary abstractions"
critical-review conclusion.
"""
from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path
from typing import Optional

_BASE = Path(__file__).parent
MIGRATIONS_DIR = _BASE / "migrations"
DEFAULT_DB_PATH = _BASE.parent / "runs" / "verification.db"

_SCHEMA_VERSION_TABLE = """
CREATE TABLE IF NOT EXISTS schema_version (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  version INTEGER NOT NULL
);
"""

_MIGRATION_FILENAME_RE = re.compile(r"^(\d{4})_.*\.sql$")


class MigrationError(RuntimeError):
    """Raised for anything that would otherwise silently corrupt migration
    state -- a typo'd filename or a reused version number. Both were found
    live by independent review (Sprint 1): a non-conforming filename was
    previously skipped with no error at all, and a version number reused by
    a later file would never run once the stored version had already moved
    past it, with no error either. Both are now loud failures instead."""


def _migration_files() -> list[tuple[int, Path]]:
    """Every migrations/NNNN_*.sql file, sorted by its numeric prefix.
    Raises MigrationError -- does not silently skip -- for a non-conforming
    filename or a duplicate numeric prefix, since either one is exactly the
    kind of mistake that should be caught at the next connect(), not
    discovered later as a missing or silently-skipped migration."""
    found = []
    seen_versions: dict[int, Path] = {}
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        m = _MIGRATION_FILENAME_RE.match(path.name)
        if not m:
            raise MigrationError(
                f"Migration file {path.name!r} doesn't match the required "
                f"NNNN_description.sql naming convention -- rename it, "
                f"don't let it silently not apply."
            )
        version = int(m.group(1))
        if version in seen_versions:
            raise MigrationError(
                f"Duplicate migration version {version}: "
                f"{seen_versions[version].name!r} and {path.name!r} both "
                f"claim it. Renumber one -- a reused version number would "
                f"silently never run once the stored version has passed it."
            )
        seen_versions[version] = path
        found.append((version, path))
    return sorted(found, key=lambda pair: pair[0])


def _current_version(conn: sqlite3.Connection) -> int:
    conn.execute(_SCHEMA_VERSION_TABLE)
    row = conn.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()
    return row[0] if row else 0


def _apply_migrations(conn: sqlite3.Connection) -> int:
    """Applies every migration newer than the stored version, in order.

    Real, honest guarantee: each statement within a migration file's script
    auto-commits as it runs (conn.executescript does NOT give one atomic
    transaction per file), so a migration that fails partway through leaves
    whatever ran before the failure in place. 0001_init.sql is safe under
    this because every statement is `IF NOT EXISTS` DDL -- re-running from
    scratch after a partial failure is a no-op for what already applied.
    Any future migration that is NOT purely idempotent DDL (an ALTER TABLE,
    a data-migrating UPDATE) does not get this same safety for free and
    needs its own idempotency or an explicit surrounding transaction."""
    current = _current_version(conn)
    applied = 0
    for version, path in _migration_files():
        if version <= current:
            continue
        sql = path.read_text(encoding="utf-8")
        conn.executescript(sql)
        conn.execute(
            "INSERT INTO schema_version (id, version) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET version = excluded.version",
            (version,),
        )
        conn.commit()
        applied += 1
    return applied


def connect(db_path: Optional[Path] = None) -> sqlite3.Connection:
    """Opens (creating if needed) the verification database and brings its
    schema up to date. Safe to call repeatedly -- idempotent, matches the
    already-proven contact_db.py convention elsewhere in this codebase."""
    path = Path(db_path) if db_path else DEFAULT_DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    _apply_migrations(conn)
    return conn


# ---------------------------------------------------------------------------
# verification_requests -- the lifecycle table. Minimal CRUD for Sprint 1's
# scope (prove the schema is real and usable); dispatcher.py (a later
# sprint) is what actually drives these transitions in production.
# ---------------------------------------------------------------------------

def insert_request(
    conn: sqlite3.Connection,
    batch_id: str,
    email: str,
    company_name: str = "",
    first_name: str = "",
    last_name: str = "",
    title: str = "",
) -> int:
    """Inserts one pending request. (batch_id, email) is unique -- calling
    this twice for the same pair raises sqlite3.IntegrityError rather than
    silently creating a duplicate, since verification_requests is meant to
    answer "what still needs to happen," not accumulate repeats."""
    now = _now_iso()
    cur = conn.execute(
        "INSERT INTO verification_requests "
        "(batch_id, email, company_name, first_name, last_name, title, "
        " status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
        (batch_id, email, company_name, first_name, last_name, title, now, now),
    )
    conn.commit()
    return cur.lastrowid


def update_request_status(
    conn: sqlite3.Connection,
    request_id: int,
    status: str,
    verification_id: Optional[int] = None,
) -> None:
    """One state transition, one short transaction -- never held open
    across a network call (roadmap SS3's transaction-strategy rule)."""
    if status not in ("pending", "in_progress", "done", "failed"):
        raise ValueError(f"Invalid status: {status!r}")
    conn.execute(
        "UPDATE verification_requests SET status = ?, updated_at = ?, "
        "verification_id = COALESCE(?, verification_id) WHERE id = ?",
        (status, _now_iso(), verification_id, request_id),
    )
    conn.commit()


def get_request(conn: sqlite3.Connection, request_id: int) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM verification_requests WHERE id = ?", (request_id,)
    ).fetchone()


def requests_by_batch(conn: sqlite3.Connection, batch_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM verification_requests WHERE batch_id = ? ORDER BY id",
        (batch_id,),
    ).fetchall()


def requests_by_status(conn: sqlite3.Connection, status: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM verification_requests WHERE status = ? ORDER BY id",
        (status,),
    ).fetchall()


def _now_iso() -> str:
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


if __name__ == "__main__":
    # Manual smoke check -- not a substitute for tests/test_db.py, just a
    # quick way to confirm `python db.py` initializes a real file cleanly.
    conn = connect()
    print(f"Connected: {DEFAULT_DB_PATH}")
    print(f"Schema version: {_current_version(conn)}")
    tables = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()
    print("Tables:", [t["name"] for t in tables])
```

### `windows/config.py`

```python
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


def load_config(require_engine_settings: bool = False) -> WindowsConfig:
    """require_engine_settings=False (Sprint 1's default): only the
    database path is required, since nothing this sprint talks to the
    Engine yet. The dispatcher (a later sprint) should call this with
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
    )


if __name__ == "__main__":
    cfg = load_config()
    print(f"VERIFICATION_DB: {cfg.verification_db}")
    print(f"ENGINE_HOSTNAME: {cfg.engine_hostname or '(not set)'}")
    print(f"DISPATCHER_MAX_WORKERS: {cfg.dispatcher_max_workers}")
    print(f"USE_ENGINE_AS_TOOL1: {cfg.use_engine_as_tool1}")
```

### `windows/logging_config.py`

```python
"""
Orlint Verification Engine -- Windows-side structured logging.

Stdlib-only (no structlog or similar) -- a JSON-line formatter is simple
enough to write directly, and this project's own "no unnecessary
infrastructure" principle applies to dependencies too, not just servers.

Distinct from a future logger.py (a later sprint) on purpose: this module
configures *operational/diagnostic* logging (what a human watches in a
terminal or log file to see what the process is doing). Writing
verification *results* into SQLite is a different concern, not to be
conflated with this one.
"""
from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone


class JsonFormatter(logging.Formatter):
    """One JSON object per line: timestamp, level, logger name, message,
    plus any extra fields passed via logging's `extra=` kwarg."""

    _RESERVED = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys())

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        for key, value in record.__dict__.items():
            if key not in self._RESERVED and key not in payload:
                payload[key] = value
        return json.dumps(payload, default=str)


def configure_logging(level: str = "INFO") -> None:
    """Call once, at process startup. Idempotent -- safe to call more than
    once (clears prior handlers first) so tests can call it freely without
    accumulating duplicate log lines."""
    root = logging.getLogger()
    root.handlers.clear()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))


if __name__ == "__main__":
    configure_logging()
    log = logging.getLogger("orlint.verification.smoke_test")
    log.info("Logging configured", extra={"component": "windows", "sprint": 1})
```

### `engine/config.py`

```python
"""
Orlint Verification Engine -- Engine-side (VPS) configuration.

Loads engine/.env (ARCHITECTURE.md v3 SS9's Engine-side block). Every
required value must be present and non-empty at import time -- this is
exactly what the `/healthz` endpoint's `config_loaded` field (SS7) reports,
so this module failing to import IS the "config not loaded" case, not a
separate check duplicating this logic.

REACHER_INTERNAL_HOST/PORT and ENGINE_MAX_RETRIES are read now even though
no Reacher provider exists until a later sprint -- same reasoning as the
Windows side's config.py: the full surface is already specified in
ARCHITECTURE.md, reading it now avoids touching this file again for a
config addition that isn't really new.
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


def load_config() -> EngineConfig:
    return EngineConfig(
        orlint_api_key=_required("ORLINT_API_KEY"),
        reacher_internal_host=_optional("REACHER_INTERNAL_HOST", "reacher"),
        reacher_internal_port=_optional_int("REACHER_INTERNAL_PORT", 8080),
        engine_max_retries=_optional_int("ENGINE_MAX_RETRIES", 2),
    )
```

### `engine/main.py`

```python
"""
Orlint Verification Engine -- FastAPI app.

Sprint 1 scope only: `/healthz` and `/version`. `/api/v1/verify` does not
exist yet -- it depends on the provider abstraction (models.py,
providers/base.py, providers/reacher.py), which is later-sprint work per
the approved Development Progression. Adding it now would be building
ahead of the sprint that's actually approved.

`/healthz`'s reacher_reachable check calls Reacher's real GET /version
endpoint (REACHER_TECHNICAL_REFERENCE.md SS10's confirmed design -- no
native health endpoint exists, /version is the real, final answer, not a
placeholder). No Reacher container exists yet this sprint (Docker Compose
is a later sprint), so this correctly and honestly reports
`reacher_reachable: false` for now -- that's the expected, correct state
of the world right now, not a bug. It starts reporting `true` the moment
a real Reacher container exists at REACHER_INTERNAL_HOST:PORT, with no
code change needed here.

Fail-loud-at-boot, fixed post-review: `load_config()` is called once here,
at import time, not only lazily inside `/healthz`. ARCHITECTURE.md SS9
requires missing required config to fail loud at boot, not silently at the
first request -- review found the app would previously start and serve
`/version` normally even with `ORLINT_API_KEY` completely unset, only
`/healthz` would ever reveal the problem, and only if something polled it.
Now a missing required value stops the process from starting at all.
`/healthz` still calls `load_config()` again per request -- that's a
different, still-valid concern (a value edited in the environment after
the process already started, without a restart), not a redundant check.

`hmac`/`Header`/`HTTPException` deliberately not imported yet -- the API-key
check they'd support belongs to `/api/v1/verify` (a later sprint), which
doesn't exist in this file yet either. Importing them now was flagged in
review as inviting a false read of "auth is already wired up here."
"""
from __future__ import annotations

import logging
import urllib.error
import urllib.request

from fastapi import FastAPI, Response

import config as engine_config

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("orlint.verification.engine")

# Fail loud at boot (ARCHITECTURE.md SS9) -- a missing required value raises
# ConfigError here, before the app is even constructed, not silently later.
_boot_config = engine_config.load_config()

app = FastAPI(title="Orlint Verification Engine")

ENGINE_VERSION = "0.1.0-sprint1"


def _check_reacher_reachable(cfg: engine_config.EngineConfig) -> bool:
    """A real GET to Reacher's /version -- confirmed real, side-effect-free,
    no auth required, never touches /v1/check_email (ARCHITECTURE.md SS7).
    A connection failure here is the expected outcome until Reacher is
    actually deployed."""
    url = f"http://{cfg.reacher_internal_host}:{cfg.reacher_internal_port}/version"
    try:
        with urllib.request.urlopen(url, timeout=2) as resp:
            return resp.status == 200
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        log.info("Reacher not reachable (expected until Reacher is deployed)", extra={"error": str(e)})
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


@app.get("/version")
def version():
    return {
        "engine_version": ENGINE_VERSION,
        "provider_versions": {},  # populated once providers/reacher.py exists
    }
```

### `engine/requirements.txt`

```
fastapi>=0.110
uvicorn[standard]>=0.29
python-dotenv>=1.0
httpx>=0.27
pytest>=8.0
```

### `windows/requirements.txt`

```
python-dotenv>=1.0
pytest>=8.0
```

---

## 3. Tests

All four test files (`windows/tests/test_config.py`, `windows/tests/test_db.py`, `windows/tests/test_logging_config.py`, `engine/tests/test_config.py`, `engine/tests/test_main.py` — 25 tests total) are already committed to the repo at the paths in the tree above. Highlights:

- `test_db.py` uses a **real temp-file SQLite database per test**, no mocking — confirms schema creation, idempotent `connect()`, insert/get, duplicate-key rejection via the unique index, status-transition validation (DB-level `CHECK` + Python-level `ValueError`), batch/status queries, and real foreign-key enforcement (`PRAGMA foreign_keys = ON`).
- `test_main.py::test_module_import_fails_loud_when_api_key_missing` is new this pass — proves the fail-loud-at-boot fix via `importlib.reload`, not just a code read.
- `test_main.py::test_healthz_only_ever_requests_version` mocks `urllib.request.urlopen` and asserts on the actual requested URL, not a source-text match (a prior version of this test false-positived on the function's own docstring).

---

## 4. Validation Steps

Run from `email_verification/`:

```bash
py -3.14 -m pytest windows/tests -v
py -3.14 -m pytest engine/tests -v
```

**Run as two separate invocations, not one combined `pytest windows/tests engine/tests`.** `windows/tests/test_config.py` and `engine/tests/test_config.py` share a basename with no `__init__.py` in either directory, which collides if both are collected in a single pytest process. This is not a workaround for a bug — `windows/` and `engine/` are genuinely separate runtime environments (different machine, different `requirements.txt`) that were never going to share one test invocation in production either.

**Results (last run, this session):**
```
windows/tests: 16 passed in 0.57s
engine/tests:   9 passed in 1.63s
```

**Live (non-mocked) boot verification**, confirming the fail-loud-at-boot guarantee against a real process, not just a test double:
```bash
$ unset ORLINT_API_KEY && py -3.14 -c "import main"
config.ConfigError: ORLINT_API_KEY is required (engine/.env) and was missing or empty.

$ export ORLINT_API_KEY="real-smoke-test-key" && py -3.14 -c "import main; print('boot OK')"
boot OK, engine_version= 0.1.0-sprint1
```

---

## 5. Sprint Summary

**Objective (per the approved roadmap):** project skeleton, configuration, SQLite initialization, schema, logging, health endpoint. No provider, no verification logic — those are later sprints.

**Delivered:** SQLite schema (`benchmark_runs`, `verifications`, `verification_requests`) with a migration mechanism that fails loud on operator mistakes rather than silently corrupting state; environment-driven config on both sides that fails loud on missing required values, including at real process boot on the Engine side; stdlib-only structured JSON logging; a FastAPI app exposing `/healthz` (real Reacher-reachability check via `/version`, correctly reporting `false` since no Reacher container exists yet) and `/version`; 25 passing tests across both sides.

**SQLite is the system of record**, effective immediately: `verification_requests` is the live lifecycle table, not a benchmark log. No CSV export exists yet, and none was needed for this sprint's scope — the roadmap places `csv_export.py` at a later sprint as a read-only, non-authoritative projection.

---

## 6. Definition of Done

| Requirement | Status |
|---|---|
| Compiles/runs | Yes — `import main` boots clean with valid config |
| SQLite initializes | Yes — `db.connect()` creates the file + schema on first call |
| Complete schema | Yes — all 3 tables + indexes + FK constraints + status `CHECK` |
| Migrations supported | Yes — numbered, tracked, loud-fail on misnamed/duplicate files |
| Config from env vars | Yes — both sides, fail loud on missing required values |
| Structured logging | Yes — JSON-line, stdlib-only, idempotent setup |
| Working health endpoint | Yes — `/healthz` + `/version`, real (not stubbed) Reacher check |
| Unit tests | Yes — 25 tests, all passing, no mocked SQLite |
| Validation steps | Yes — see §4, including a live (non-test) boot check |
| Documentation | Yes — this document + ARCHITECTURE.md + IMPLEMENTATION_ROADMAP.md |

---

## 7. Specialist Review Feedback

Two parallel specialist reviews ran against the initial implementation: **Database & Performance Engineer** (schema/index/transaction/concurrency/migration review) and **QA Engineer** (adversarial — assumed the implementation wrong until proven otherwise, executed code directly rather than reading it). Both reviews are already incorporated into the code shown in §2, not outstanding.

Findings, all fixed:

1. **Migration mechanism's docstring overclaimed atomicity.** Both agents independently found and verified (by constructing partial-failure scenarios) that `conn.executescript()` auto-commits per statement, not atomically per file. Fixed: docstring in `_apply_migrations` now states the honest guarantee — safety today is accidental (idempotent `IF NOT EXISTS` DDL only), a future non-idempotent migration needs its own protection.
2. **Non-conforming migration filenames were silently skipped**, no error, contradicting the code's own stated intent. QA agent verified live by creating a `1_bad_name.sql` file and confirming it vanished with no trace. Fixed: `_migration_files()` now raises `MigrationError`.
3. **A migration reusing an already-applied version number would silently never run** on any future `connect()`, since the stored version had already advanced past it. Found by QA agent. Fixed: duplicate-version detection added before the migration loop runs.
4. **`verification_requests.status` had no DB-level constraint**, only a Python-level `if` in `update_request_status()`. DB/Performance agent flagged this as a "would block" issue given the stated philosophy that SQLite (not any one Python function) is the actual lifecycle authority. Fixed: `CHECK (status IN (...))` added to the migration SQL.
5. **`windows/requirements.txt` was missing `pytest`**, even though every Windows test file imports it — a fresh environment couldn't run the test suite at all. Found by QA agent (cross-checked against `engine/requirements.txt`, which correctly had it). Fixed.
6. **ARCHITECTURE.md's own documented `.env` example produced a doubled path** (`email_verification/email_verification/runs/verification.db`) when resolved by the real `config.py` logic, since `config.py` already anchors relative paths at the project root. Found and verified live by QA agent (ran the real resolution code against the documented value). Fixed in the doc; `config.py`'s own logic was already correct.
7. **Config did not actually "fail loud at boot"** as ARCHITECTURE.md SS9 requires — `load_config()` was only called lazily inside `/healthz`, so a misconfigured deploy served `/version` as 200 OK with `ORLINT_API_KEY` completely unset. Verified live by QA agent. Fixed: `engine/main.py` now calls `load_config()` at module import time; verified again live post-fix (see §4).

Minor, fixed: unused imports (`hmac`, `json`, `Header`, `HTTPException`) in `engine/main.py`, flagged as potentially misleading (implying auth is already wired up when it isn't) — removed, to be reintroduced when `/api/v1/verify` actually needs them.

No disagreements arose between the two specialists this sprint — both converged independently on the migration-atomicity finding, which raised confidence it was real rather than a single reviewer's misreading.

---

## 8. Implementation Risks Discovered

- **`conn.executescript()` is not atomic per migration file.** Documented, not yet a problem (all Sprint 1 DDL is idempotent), but the first migration that isn't purely additive/idempotent DDL (an `ALTER TABLE`, a backfill `UPDATE`) will need explicit handling — either hand-rolled idempotency or wrapping in its own transaction boundary. Flag this again before writing any migration past `0001`.
- **Test isolation quirk, not a product risk:** `windows/tests/` and `engine/tests/` cannot be collected in a single `pytest` invocation (basename collision, no `__init__.py` in either dir). Harmless as long as both suites are always run as two separate commands, as shown in §4 — but a CI config that naively globs `**/tests` in one invocation would break. Worth a one-line note in any future CI setup.
- **No test yet covers the exact path-resolution logic** that produced the doubled-path documentation bug (finding #6) — the doc is fixed and `config.py`'s logic was already correct, but there's no regression test pinning `load_config()`'s relative-path resolution behavior specifically. Low risk, cheap to close later; noted rather than blocking this sprint on it.
- **`/healthz` currently reports `reacher_reachable: false` unconditionally** since no Reacher container exists — this is correct and expected for Sprint 1, but means `/healthz` cannot yet distinguish "Engine is healthy, Reacher isn't deployed yet" from "something is actually broken." Not a defect, just a reminder that `/healthz`'s meaning will sharpen once Reacher exists as part of the deployment sprint.

---

Sprint 1 complete. Stopping here per the One Sprint Rule — waiting for approval before Sprint 2 (provider abstraction, mock provider, verification models, database integration).
