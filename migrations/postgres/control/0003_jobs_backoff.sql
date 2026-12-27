-- Retry backoff scheduling column and runnable job index for durable jobs (PostgreSQL).

ALTER TABLE jobs ADD COLUMN next_run_at TEXT;

CREATE INDEX IF NOT EXISTS idx_jobs_runnable
    ON jobs(status, next_run_at, created_at);
