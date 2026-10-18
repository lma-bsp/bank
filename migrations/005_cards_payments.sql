CREATE TABLE IF NOT EXISTS cards (
    card_id      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    customer_id  UUID NOT NULL REFERENCES customers(customer_id),
    account_id   UUID NOT NULL REFERENCES accounts(account_id),
    label        TEXT NOT NULL DEFAULT '',
    pan          TEXT NOT NULL UNIQUE,
    last4        TEXT NOT NULL,
    cvv_hash     TEXT NOT NULL,
    exp_month    INT NOT NULL,
    exp_year     INT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'active',
    cvv_failures INT NOT NULL DEFAULT 0,
    per_txn_limit NUMERIC(20,4),
    daily_limit  NUMERIC(20,4),
    created_ts   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS cards_customer_idx ON cards (customer_id);

CREATE TABLE IF NOT EXISTS checkouts (
    checkout_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id      UUID NOT NULL REFERENCES orgs(org_id),
    amount      NUMERIC(20,4) NOT NULL CHECK (amount > 0),
    description TEXT,
    reference   TEXT,
    success_url TEXT,
    token       TEXT NOT NULL UNIQUE,
    status      TEXT NOT NULL DEFAULT 'open',
    paid_journal UUID REFERENCES journals(journal_id),
    expires_ts  TIMESTAMPTZ NOT NULL,
    created_ts  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (org_id, reference)
);

CREATE TABLE IF NOT EXISTS card_auths (
    auth_id     UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    card_id     UUID NOT NULL REFERENCES cards(card_id),
    org_id      UUID NOT NULL REFERENCES orgs(org_id),
    amount      NUMERIC(20,4) NOT NULL CHECK (amount > 0),
    captured    NUMERIC(20,4) NOT NULL DEFAULT 0,
    refunded    NUMERIC(20,4) NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'authorized',
    idem_key    TEXT NOT NULL,
    checkout_id UUID REFERENCES checkouts(checkout_id),
    description TEXT,
    created_ts  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_ts  TIMESTAMPTZ NOT NULL,
    UNIQUE (org_id, idem_key)
);

CREATE TABLE IF NOT EXISTS webhook_endpoints (
    endpoint_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_kind  TEXT NOT NULL,
    owner_id    TEXT NOT NULL,
    url         TEXT NOT NULL,
    secret      TEXT NOT NULL,
    enabled     BOOLEAN NOT NULL DEFAULT TRUE,
    created_ts  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS webhook_endpoints_owner_idx ON webhook_endpoints (owner_kind, owner_id);

CREATE TABLE IF NOT EXISTS webhook_events (
    event_id    UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    endpoint_id UUID NOT NULL REFERENCES webhook_endpoints(endpoint_id),
    type        TEXT NOT NULL,
    payload     JSONB NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',
    attempts    INT NOT NULL DEFAULT 0,
    next_attempt_ts TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_error  TEXT,
    created_ts  TIMESTAMPTZ NOT NULL DEFAULT now(),
    delivered_ts TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS webhook_due_idx ON webhook_events (next_attempt_ts) WHERE status = 'pending';
