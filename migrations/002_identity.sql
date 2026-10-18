CREATE TABLE IF NOT EXISTS customers (
    customer_id  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    discord_id   TEXT UNIQUE,
    handle       TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    role         TEXT NOT NULL DEFAULT 'customer',
    status       TEXT NOT NULL DEFAULT 'active',
    totp_secret  TEXT,
    totp_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    created_ts   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT customers_role_shape CHECK (role ~ '^[a-z][a-z0-9_]*$'),
    CONSTRAINT customers_handle_shape CHECK (handle ~ '^[a-z0-9][a-z0-9_]{1,31}$')
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash  TEXT PRIMARY KEY,
    customer_id UUID NOT NULL REFERENCES customers(customer_id),
    created_ts  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_ts  TIMESTAMPTZ NOT NULL,
    user_agent  TEXT
);
CREATE INDEX IF NOT EXISTS sessions_customer_idx ON sessions (customer_id);

CREATE TABLE IF NOT EXISTS step_up_challenges (
    challenge_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    customer_id  UUID NOT NULL REFERENCES customers(customer_id),
    purpose      TEXT NOT NULL,
    payload      JSONB NOT NULL,
    attempts     INT NOT NULL DEFAULT 0,
    expires_ts   TIMESTAMPTZ NOT NULL,
    consumed_ts  TIMESTAMPTZ,
    created_ts   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS api_keys (
    key_id      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    prefix      TEXT NOT NULL UNIQUE,
    key_hash    TEXT NOT NULL,
    owner_kind  TEXT NOT NULL,
    owner_id    TEXT NOT NULL,
    label       TEXT NOT NULL DEFAULT '',
    scopes      TEXT[] NOT NULL DEFAULT '{}',
    status      TEXT NOT NULL DEFAULT 'active',
    created_by  UUID REFERENCES customers(customer_id),
    created_ts  TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_ts TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS audit_log (
    audit_id   BIGSERIAL PRIMARY KEY,
    ts         TIMESTAMPTZ NOT NULL DEFAULT now(),
    actor_kind TEXT NOT NULL,
    actor_id   TEXT,
    action     TEXT NOT NULL,
    target     TEXT,
    detail     JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS audit_actor_idx ON audit_log (actor_id, audit_id DESC);

DROP TRIGGER IF EXISTS audit_no_mutation ON audit_log;
CREATE TRIGGER audit_no_mutation BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION bank_forbid_mutation();
