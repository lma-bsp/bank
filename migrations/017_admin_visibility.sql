-- Admin visibility and activity logging.

-- Drill-down unlock (one per session, see app/api/admin_views.py) and where a session came from.
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS admin_view_until TIMESTAMPTZ;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS ip_address TEXT;

-- Audit rows carry the request origin. Still append-only (trigger from 002).
ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS ip TEXT;
ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS user_agent TEXT;
CREATE INDEX IF NOT EXISTS audit_action_idx ON audit_log (action, audit_id DESC);
CREATE INDEX IF NOT EXISTS audit_target_idx ON audit_log (target, audit_id DESC);
CREATE INDEX IF NOT EXISTS audit_ts_idx ON audit_log (ts);
CREATE INDEX IF NOT EXISTS audit_ip_idx ON audit_log (ip, audit_id DESC) WHERE ip IS NOT NULL;

-- Operational rail log (polls, payout calls). High volume, so unlike audit_log it is pruned
-- (jobs.prune_rail_events, 90 days).
CREATE TABLE IF NOT EXISTS rail_events (
    event_id   BIGSERIAL PRIMARY KEY,
    ts         TIMESTAMPTZ NOT NULL DEFAULT now(),
    rail       TEXT NOT NULL,
    kind       TEXT NOT NULL CHECK (kind ~ '^[a-z][a-z0-9_]*$'),
    ok         BOOLEAN NOT NULL DEFAULT TRUE,
    ref        TEXT,
    amount     NUMERIC(20,4),
    detail     JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS rail_events_kind_idx ON rail_events (rail, kind, event_id DESC);
CREATE INDEX IF NOT EXISTS rail_events_ts_idx ON rail_events (ts);

-- Global ledger feed (keyset on created_ts, journal_id) and drill-down lists.
CREATE INDEX IF NOT EXISTS journals_created_idx ON journals (created_ts DESC, journal_id DESC);
CREATE INDEX IF NOT EXISTS journals_kind_created_idx ON journals (kind, created_ts DESC, journal_id DESC);
CREATE INDEX IF NOT EXISTS withdrawals_customer_idx ON withdrawals (customer_id, created_ts DESC);
CREATE INDEX IF NOT EXISTS webhook_events_created_idx ON webhook_events (created_ts DESC);
CREATE INDEX IF NOT EXISTS journals_reverses_idx ON journals (reverses) WHERE reverses IS NOT NULL;
