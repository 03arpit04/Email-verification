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
