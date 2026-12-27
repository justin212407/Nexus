-- Per-tenant database initial schema for NEXUS (PostgreSQL).

CREATE TABLE IF NOT EXISTS incidents (
    id BIGSERIAL PRIMARY KEY,
    ticket_id TEXT NOT NULL UNIQUE,
    customer_email TEXT,
    root_cause TEXT,
    confidence_pct INTEGER,
    severity TEXT,
    affected_service TEXT,
    linear_issue_id TEXT,
    signals_used TEXT,
    brief_json TEXT,
    dispatched INTEGER DEFAULT 0,
    resolved_at TEXT,
    created_at TEXT DEFAULT (to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'))
);

CREATE TABLE IF NOT EXISTS ticket_reviews (
    ticket_id TEXT PRIMARY KEY REFERENCES incidents(ticket_id),
    environment TEXT NOT NULL,
    message_body TEXT NOT NULL,
    received_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS review_actions (
    request_id TEXT PRIMARY KEY,
    ticket_id TEXT NOT NULL REFERENCES ticket_reviews(ticket_id),
    action TEXT NOT NULL,
    content TEXT NOT NULL,
    destination TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
);

CREATE INDEX IF NOT EXISTS idx_incidents_customer ON incidents(customer_email);
CREATE INDEX IF NOT EXISTS idx_incidents_service ON incidents(affected_service);
CREATE INDEX IF NOT EXISTS idx_incidents_cause ON incidents(root_cause);
