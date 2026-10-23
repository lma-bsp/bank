-- BANK. <-> Exchange (TSE) link: moving money both ways between a customer's BANK. account and
-- their Exchange account (app/services/exchange_link.py, app/services/exchange_client.py).

-- One row per link. link_id and link_ref are minted by whichever side starts the link and are the
-- same on both sides. link_ref is what the Exchange credits deposits by: /rail/v1/transactions
-- derives it from the sending account (never from the memo).
CREATE TABLE IF NOT EXISTS exchange_links (
    link_id             UUID PRIMARY KEY,
    link_ref            TEXT NOT NULL UNIQUE,
    customer_id         UUID NOT NULL REFERENCES customers(customer_id),
    account_id          UUID NOT NULL REFERENCES accounts(account_id),
    discord_id          TEXT NOT NULL,
    exchange_account_id TEXT,
    initiated_by        TEXT NOT NULL DEFAULT 'bank',
    status              TEXT NOT NULL DEFAULT 'pending',
    status_reason       TEXT,
    created_ts          TIMESTAMPTZ NOT NULL DEFAULT now(),
    activated_ts        TIMESTAMPTZ,
    revoked_ts          TIMESTAMPTZ,
    CONSTRAINT exchange_links_status_chk
        CHECK (status IN ('pending', 'active', 'revoked', 'suspended')),
    CONSTRAINT exchange_links_initiated_chk CHECK (initiated_by IN ('bank', 'exchange'))
);
-- A customer has at most one live link, and an account belongs to at most one live link.
CREATE UNIQUE INDEX IF NOT EXISTS exchange_links_customer_live
    ON exchange_links (customer_id) WHERE status IN ('pending', 'active', 'suspended');
CREATE UNIQUE INDEX IF NOT EXISTS exchange_links_account_live
    ON exchange_links (account_id) WHERE status IN ('pending', 'active', 'suspended');

-- Money moved through a link. send = a transfer to the Exchange's settlement account (memo
-- TSE:{link_ref}), posted at once. pull = a withdrawal the bank asked the Exchange to make
-- (move_id is the pull_id the Exchange keys it by), settled when the Exchange's payout lands.
CREATE TABLE IF NOT EXISTS exchange_moves (
    move_id                UUID PRIMARY KEY,
    link_id                UUID NOT NULL REFERENCES exchange_links(link_id),
    customer_id            UUID NOT NULL REFERENCES customers(customer_id),
    account_id             UUID NOT NULL REFERENCES accounts(account_id),
    direction              TEXT NOT NULL,
    amount                 NUMERIC(20,4) NOT NULL CHECK (amount > 0),
    fee                    NUMERIC(20,4) NOT NULL DEFAULT 0,
    status                 TEXT NOT NULL,
    journal_id             UUID REFERENCES journals(journal_id),
    exchange_withdrawal_id TEXT,
    settled_amount         NUMERIC(20,4),
    error                  TEXT,
    created_ts             TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_ts             TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT exchange_moves_direction_chk CHECK (direction IN ('send', 'pull')),
    CONSTRAINT exchange_moves_status_chk
        CHECK (status IN ('sent', 'requested', 'pending', 'settled', 'failed'))
);
CREATE INDEX IF NOT EXISTS exchange_moves_customer_idx ON exchange_moves (customer_id, created_ts DESC);
CREATE INDEX IF NOT EXISTS exchange_moves_open_idx
    ON exchange_moves (account_id) WHERE status IN ('requested', 'pending');

-- Calls to the Exchange whose outcome was ambiguous (network error, 5xx), or that must happen
-- even though the request that wanted them is over. Retried with the same body until the
-- Exchange answers: 2xx = done, 4xx = failed (needs a human).
CREATE TABLE IF NOT EXISTS exchange_outbox (
    outbox_id       BIGSERIAL PRIMARY KEY,
    kind            TEXT NOT NULL,
    idem_key        TEXT NOT NULL UNIQUE,
    payload         JSONB NOT NULL,
    status          TEXT NOT NULL DEFAULT 'pending',
    attempts        INT NOT NULL DEFAULT 0,
    next_attempt_ts TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_error      TEXT,
    created_ts      TIMESTAMPTZ NOT NULL DEFAULT now(),
    done_ts         TIMESTAMPTZ,
    CONSTRAINT exchange_outbox_status_chk CHECK (status IN ('pending', 'done', 'failed', 'parked'))
);
CREATE INDEX IF NOT EXISTS exchange_outbox_due_idx
    ON exchange_outbox (next_attempt_ts) WHERE status = 'pending';

-- Feature flags, all off until an admin turns them on (Admin > Settings > Exchange).
INSERT INTO bank_settings (key, value) VALUES ('exchange',
    '{"enabled": false, "deposits": false, "pulls": false, "secured_loans": false}'::jsonb)
ON CONFLICT (key) DO NOTHING;
