-- Orlint Verification Engine -- deferred exactly-once retry queue.
--
-- A temporary/unknown result (Reacher's own result="unknown", or a
-- transport-level failure reaching the Engine at all) no longer becomes
-- a final 'done'/'failed' row on the first attempt. It becomes
-- 'pending_retry' instead, eligible for exactly ONE deferred re-attempt
-- after retry_eligible_at. Whatever that one retry produces -- resolved
-- or still temporary -- is final. No email can ever be retried more than
-- once: retry_count is hard-capped by a CHECK constraint, not just
-- application discipline, matching this project's established pattern
-- (verification_requests.status already had a CHECK before this file).
--
-- SQLite cannot ALTER a CHECK constraint or add one to an existing
-- column in place, so this rebuilds the table (the standard SQLite
-- recipe), wrapped in an explicit transaction so a crash mid-rebuild
-- rolls back to the original table intact rather than leaving it half
-- migrated.

BEGIN;

DROP TABLE IF EXISTS verification_requests_new;

CREATE TABLE verification_requests_new (
  id INTEGER PRIMARY KEY,
  batch_id TEXT NOT NULL,
  email TEXT NOT NULL,
  company_name TEXT,
  first_name TEXT,
  last_name TEXT,
  title TEXT,
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending', 'in_progress', 'done', 'failed', 'pending_retry')),
  -- Structural guarantee, not just app-level discipline: an email can
  -- reach retry_count=1 only once (the one deferred retry), and once a
  -- row is 'done' or 'failed' no code path ever re-marks it
  -- 'pending_retry' again -- see dispatcher.py's process_retries().
  retry_count INTEGER NOT NULL DEFAULT 0 CHECK (retry_count IN (0, 1)),
  -- NULL until a temporary result sets it to now()+RETRY_DELAY_SECONDS.
  -- Never touched again after the one retry attempt runs.
  retry_eligible_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  verification_id INTEGER REFERENCES verifications(id)
);

INSERT INTO verification_requests_new
  (id, batch_id, email, company_name, first_name, last_name, title,
   status, retry_count, retry_eligible_at, created_at, updated_at, verification_id)
SELECT
  id, batch_id, email, company_name, first_name, last_name, title,
  status, 0, NULL, created_at, updated_at, verification_id
FROM verification_requests;

DROP TABLE verification_requests;
ALTER TABLE verification_requests_new RENAME TO verification_requests;

CREATE INDEX IF NOT EXISTS idx_requests_batch ON verification_requests(batch_id);
CREATE INDEX IF NOT EXISTS idx_requests_status ON verification_requests(status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_requests_batch_email ON verification_requests(batch_id, email);
-- Partial index: only 'pending_retry' rows are ever queried by
-- retry_eligible_at (process_retries()'s one real query), so indexing
-- the full column for every row regardless of status would be waste.
CREATE INDEX IF NOT EXISTS idx_requests_retry_eligible
  ON verification_requests(retry_eligible_at) WHERE status = 'pending_retry';

COMMIT;
