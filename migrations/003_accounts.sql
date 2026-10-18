ALTER TABLE accounts ADD COLUMN IF NOT EXISTS number TEXT;
ALTER TABLE accounts ADD COLUMN IF NOT EXISTS nickname TEXT;
ALTER TABLE accounts ADD COLUMN IF NOT EXISTS interest_rate_apy NUMERIC(8,6) NOT NULL DEFAULT 0;
ALTER TABLE accounts ADD COLUMN IF NOT EXISTS daily_out_limit NUMERIC(20,4);
CREATE UNIQUE INDEX IF NOT EXISTS accounts_number_uq ON accounts (number) WHERE number IS NOT NULL;
CREATE INDEX IF NOT EXISTS accounts_owner_idx ON accounts (owner_kind, owner_id);

CREATE TABLE IF NOT EXISTS payees (
    payee_id   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id   UUID NOT NULL REFERENCES customers(customer_id),
    account_id UUID NOT NULL REFERENCES accounts(account_id),
    label      TEXT NOT NULL,
    created_ts TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (owner_id, account_id)
);

CREATE TABLE IF NOT EXISTS scheduled_transfers (
    schedule_id  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    created_by   UUID NOT NULL REFERENCES customers(customer_id),
    from_account UUID NOT NULL REFERENCES accounts(account_id),
    to_account   UUID NOT NULL REFERENCES accounts(account_id),
    amount       NUMERIC(20,4) NOT NULL CHECK (amount > 0),
    memo         TEXT,
    frequency    TEXT NOT NULL,
    next_run_ts  TIMESTAMPTZ NOT NULL,
    status       TEXT NOT NULL DEFAULT 'active',
    failures     INT NOT NULL DEFAULT 0,
    last_error   TEXT,
    created_ts   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT sched_freq_shape CHECK (frequency ~ '^[a-z][a-z0-9_]*$')
);
CREATE INDEX IF NOT EXISTS sched_due_idx ON scheduled_transfers (next_run_ts) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS statements (
    statement_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    account_id   UUID NOT NULL REFERENCES accounts(account_id),
    period_start DATE NOT NULL,
    period_end   DATE NOT NULL,
    opening      NUMERIC(20,4) NOT NULL,
    closing      NUMERIC(20,4) NOT NULL,
    lines        JSONB NOT NULL,
    token        TEXT NOT NULL UNIQUE,
    created_ts   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (account_id, period_start)
);

CREATE TABLE IF NOT EXISTS interest_accruals (
    account_id UUID NOT NULL REFERENCES accounts(account_id),
    accrual_date DATE NOT NULL,
    amount NUMERIC(20,6) NOT NULL,
    posted_journal UUID REFERENCES journals(journal_id),
    PRIMARY KEY (account_id, accrual_date)
);
