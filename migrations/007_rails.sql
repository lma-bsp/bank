CREATE TABLE IF NOT EXISTS rail_clients (
    client_id  TEXT PRIMARY KEY,
    secret     TEXT NOT NULL,
    label      TEXT NOT NULL DEFAULT '',
    account_id UUID NOT NULL REFERENCES accounts(account_id),
    enabled    BOOLEAN NOT NULL DEFAULT TRUE,
    created_ts TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS rail_transactions (
    rail        TEXT NOT NULL,
    external_id TEXT NOT NULL,
    direction   TEXT NOT NULL,
    amount      NUMERIC(20,4) NOT NULL,
    reference   TEXT,
    status      TEXT NOT NULL DEFAULT 'credited',
    journal_id  UUID REFERENCES journals(journal_id),
    created_ts  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (rail, external_id)
);

CREATE TABLE IF NOT EXISTS rail_cursors (
    rail   TEXT PRIMARY KEY,
    cursor TEXT
);

CREATE TABLE IF NOT EXISTS withdrawals (
    withdrawal_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    customer_id   UUID NOT NULL REFERENCES customers(customer_id),
    account_id    UUID NOT NULL REFERENCES accounts(account_id),
    rail          TEXT NOT NULL,
    destination   TEXT NOT NULL,
    amount        NUMERIC(20,4) NOT NULL CHECK (amount > 0),
    status        TEXT NOT NULL DEFAULT 'processing',
    journal_id    UUID REFERENCES journals(journal_id),
    rail_ref      TEXT,
    error         TEXT,
    created_ts    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_ts    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS withdrawals_status_idx ON withdrawals (status);

CREATE TABLE IF NOT EXISTS partner_payouts (
    client_id TEXT NOT NULL REFERENCES rail_clients(client_id),
    idem_key  TEXT NOT NULL,
    response  JSONB NOT NULL,
    created_ts TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (client_id, idem_key)
);
