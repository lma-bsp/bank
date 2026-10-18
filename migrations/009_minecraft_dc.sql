-- Minecraft identity links (proved by a small payment) and raw feed data for the DC Treasury rail.
CREATE TABLE IF NOT EXISTS minecraft_links (
    customer_id  UUID PRIMARY KEY REFERENCES customers(customer_id),
    mc_uuid      TEXT NOT NULL UNIQUE,
    mc_username  TEXT,
    verified_ts  TIMESTAMPTZ NOT NULL DEFAULT now(),
    matched_txn  TEXT
);

CREATE TABLE IF NOT EXISTS minecraft_link_challenges (
    challenge_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    customer_id  UUID NOT NULL REFERENCES customers(customer_id),
    amount       NUMERIC(20,2) NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending',
    expires_ts   TIMESTAMPTZ NOT NULL,
    matched_txn  TEXT,
    created_ts   TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- One pending challenge per amount, so an exact amount identifies who is linking.
CREATE UNIQUE INDEX IF NOT EXISTS link_challenge_amount_pending
    ON minecraft_link_challenges (amount) WHERE status = 'pending';
CREATE UNIQUE INDEX IF NOT EXISTS link_challenge_customer_pending
    ON minecraft_link_challenges (customer_id) WHERE status = 'pending';

ALTER TABLE rail_transactions ADD COLUMN IF NOT EXISTS payer TEXT;
ALTER TABLE rail_transactions ADD COLUMN IF NOT EXISTS raw JSONB;
