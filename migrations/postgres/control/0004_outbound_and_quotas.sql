-- Outbound delivery receipts and per-tenant quota usage events (PostgreSQL).

CREATE TABLE IF NOT EXISTS outbound_deliveries (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    ticket_id TEXT NOT NULL,
    channel TEXT NOT NULL CHECK (channel IN ('intercom_note', 'slack_escalation', 'intercom_reply')),
    destination TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'failed', 'disabled', 'simulated')),
    request_id TEXT,
    payload_hash TEXT,
    external_id TEXT,
    http_status INTEGER,
    error_message TEXT,
    actor_id TEXT,
    created_at TEXT NOT NULL DEFAULT (to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
);

CREATE TABLE IF NOT EXISTS tenant_quota_events (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    metric TEXT NOT NULL CHECK (metric IN ('webhook', 'ticket')),
    reference_id TEXT,
    created_at TEXT NOT NULL DEFAULT (to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
);

CREATE INDEX IF NOT EXISTS idx_outbound_deliveries_tenant_created
    ON outbound_deliveries(tenant_id, created_at);
CREATE INDEX IF NOT EXISTS idx_outbound_deliveries_tenant_ticket
    ON outbound_deliveries(tenant_id, ticket_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_outbound_deliveries_tenant_request
    ON outbound_deliveries(tenant_id, request_id)
    WHERE request_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_tenant_quota_events_tenant_created
    ON tenant_quota_events(tenant_id, created_at);
CREATE INDEX IF NOT EXISTS idx_tenant_quota_events_tenant_metric_created
    ON tenant_quota_events(tenant_id, metric, created_at);
