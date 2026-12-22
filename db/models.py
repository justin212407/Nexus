"""Schema constants for NEXUS control and tenant SQLite databases."""

# Legacy inline SQL constants retained for compatibility with direct imports.
# Authoritative DDL lives in migrations/control/*.sql and migrations/tenant/*.sql.

CREATE_INCIDENTS_TABLE = """
CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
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
    created_at TEXT DEFAULT (datetime('now'))
);
"""

CREATE_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_incidents_customer ON incidents(customer_email)",
    "CREATE INDEX IF NOT EXISTS idx_incidents_service  ON incidents(affected_service)",
    "CREATE INDEX IF NOT EXISTS idx_incidents_cause    ON incidents(root_cause)",
]

CONTROL_REQUIRED_TABLES: frozenset[str] = frozenset(
    {
        "schema_migrations",
        "tenants",
        "users",
        "sessions",
        "email_tokens",
        "tenant_secrets",
        "jobs",
        "audit_log",
        "platform_admins",
        "admin_sessions",
        "outbound_deliveries",
        "tenant_quota_events",
        "user_totp",
        "user_totp_recovery_codes",
        "user_oidc_identities",
        "mfa_challenges",
    }
)

TENANT_REQUIRED_TABLES: frozenset[str] = frozenset(
    {
        "schema_migrations",
        "incidents",
        "ticket_reviews",
        "review_actions",
    }
)
