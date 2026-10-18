CREATE UNIQUE INDEX IF NOT EXISTS accounts_system_uq ON accounts (kind) WHERE owner_kind = 'system';

CREATE TABLE IF NOT EXISTS orgs (
    org_id     UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name       TEXT NOT NULL,
    handle     TEXT NOT NULL UNIQUE,
    status     TEXT NOT NULL DEFAULT 'active',
    approval_threshold NUMERIC(20,4),
    created_by UUID NOT NULL REFERENCES customers(customer_id),
    created_ts TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT orgs_handle_shape CHECK (handle ~ '^[a-z0-9][a-z0-9_]{1,31}$')
);

CREATE TABLE IF NOT EXISTS org_members (
    org_id      UUID NOT NULL REFERENCES orgs(org_id),
    customer_id UUID NOT NULL REFERENCES customers(customer_id),
    role        TEXT NOT NULL,
    added_ts    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (org_id, customer_id),
    CONSTRAINT org_members_role_shape CHECK (role ~ '^[a-z][a-z0-9_]*$')
);
CREATE INDEX IF NOT EXISTS org_members_customer_idx ON org_members (customer_id);

-- Maker-checker queue: a payment above the org threshold waits here for another member.
CREATE TABLE IF NOT EXISTS pending_actions (
    action_id    UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id       UUID NOT NULL REFERENCES orgs(org_id),
    kind         TEXT NOT NULL,
    payload      JSONB NOT NULL,
    requested_by UUID NOT NULL REFERENCES customers(customer_id),
    status       TEXT NOT NULL DEFAULT 'pending',
    decided_by   UUID REFERENCES customers(customer_id),
    decided_ts   TIMESTAMPTZ,
    result       JSONB,
    created_ts   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT pending_kind_shape CHECK (kind ~ '^[a-z][a-z0-9_]*$')
);
CREATE INDEX IF NOT EXISTS pending_org_idx ON pending_actions (org_id, status);

CREATE TABLE IF NOT EXISTS invoices (
    invoice_id   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id       UUID NOT NULL REFERENCES orgs(org_id),
    number       TEXT NOT NULL,
    bill_to_account UUID REFERENCES accounts(account_id),
    bill_to_label TEXT,
    description  TEXT,
    amount       NUMERIC(20,4) NOT NULL CHECK (amount > 0),
    due_date     DATE,
    status       TEXT NOT NULL DEFAULT 'open',
    token        TEXT NOT NULL UNIQUE,
    paid_journal UUID REFERENCES journals(journal_id),
    created_by   UUID NOT NULL REFERENCES customers(customer_id),
    created_ts   TIMESTAMPTZ NOT NULL DEFAULT now(),
    paid_ts      TIMESTAMPTZ,
    UNIQUE (org_id, number)
);

CREATE TABLE IF NOT EXISTS payroll_batches (
    batch_id    UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id      UUID NOT NULL REFERENCES orgs(org_id),
    from_account UUID NOT NULL REFERENCES accounts(account_id),
    label       TEXT NOT NULL,
    total       NUMERIC(20,4) NOT NULL,
    status      TEXT NOT NULL DEFAULT 'draft',
    created_by  UUID NOT NULL REFERENCES customers(customer_id),
    created_ts  TIMESTAMPTZ NOT NULL DEFAULT now(),
    executed_ts TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS payroll_items (
    item_id    UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    batch_id   UUID NOT NULL REFERENCES payroll_batches(batch_id),
    to_account UUID NOT NULL REFERENCES accounts(account_id),
    amount     NUMERIC(20,4) NOT NULL CHECK (amount > 0),
    memo       TEXT
);
