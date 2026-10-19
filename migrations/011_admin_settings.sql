-- Admin-tunable settings: switched-off pages, per-type account terms and fees, withdrawal methods.
CREATE TABLE IF NOT EXISTS bank_settings (
    key        TEXT PRIMARY KEY,
    value      JSONB NOT NULL,
    updated_ts TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Terms per account type. APY, limits and overdraft are copied onto every account of the type
-- (accounts keep their own columns so interest, overdraft and limit checks read one place);
-- fees are read from here when charged.
CREATE TABLE IF NOT EXISTS account_products (
    kind                  TEXT PRIMARY KEY,
    interest_rate_apy     NUMERIC(8,6) NOT NULL DEFAULT 0,
    daily_out_limit       NUMERIC(20,4),
    overdraft_limit       NUMERIC(20,4) NOT NULL DEFAULT 0,
    overdraft_apr         NUMERIC(8,6) NOT NULL DEFAULT 0,
    monthly_fee           NUMERIC(20,4) NOT NULL DEFAULT 0,
    monthly_fee_waive_min NUMERIC(20,4),
    transfer_fee_flat     NUMERIC(20,4) NOT NULL DEFAULT 0,
    transfer_fee_pct      NUMERIC(8,6) NOT NULL DEFAULT 0,
    updated_ts            TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO account_products (kind, interest_rate_apy, daily_out_limit) VALUES
    ('checking', 0, 25000), ('savings', 0.02, 25000) ON CONFLICT DO NOTHING;

-- Set when an admin gives one account its own terms; product changes then skip it.
ALTER TABLE accounts ADD COLUMN IF NOT EXISTS custom_terms BOOLEAN NOT NULL DEFAULT FALSE;

-- No row = enabled, no limits, no fee.
CREATE TABLE IF NOT EXISTS withdrawal_methods (
    rail       TEXT PRIMARY KEY,
    enabled    BOOLEAN NOT NULL DEFAULT TRUE,
    label      TEXT,
    note       TEXT,
    min_amount NUMERIC(20,4),
    max_amount NUMERIC(20,4),
    fee_flat   NUMERIC(20,4) NOT NULL DEFAULT 0,
    fee_pct    NUMERIC(8,6) NOT NULL DEFAULT 0,
    updated_ts TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS fee NUMERIC(20,4) NOT NULL DEFAULT 0;
