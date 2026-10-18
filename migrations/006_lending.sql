ALTER TABLE accounts ADD COLUMN IF NOT EXISTS overdraft_limit NUMERIC(20,4) NOT NULL DEFAULT 0;
ALTER TABLE accounts ADD COLUMN IF NOT EXISTS overdraft_apr NUMERIC(8,6) NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS loan_products (
    product_id   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name         TEXT NOT NULL UNIQUE,
    apr          NUMERIC(8,6) NOT NULL,
    min_amount   NUMERIC(20,4) NOT NULL,
    max_amount   NUMERIC(20,4) NOT NULL,
    min_term     INT NOT NULL,
    max_term     INT NOT NULL,
    origination_fee_pct NUMERIC(8,6) NOT NULL DEFAULT 0,
    late_fee     NUMERIC(20,4) NOT NULL DEFAULT 0,
    min_score    INT NOT NULL DEFAULT 0,
    auto_approve_score INT NOT NULL DEFAULT 700,
    active       BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS loans (
    loan_id      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    customer_id  UUID NOT NULL REFERENCES customers(customer_id),
    product_id   UUID NOT NULL REFERENCES loan_products(product_id),
    principal    NUMERIC(20,4) NOT NULL,
    apr          NUMERIC(8,6) NOT NULL,
    term_months  INT NOT NULL,
    late_fee     NUMERIC(20,4) NOT NULL DEFAULT 0,
    status       TEXT NOT NULL DEFAULT 'pending',
    deposit_account UUID NOT NULL REFERENCES accounts(account_id),
    repay_account   UUID NOT NULL REFERENCES accounts(account_id),
    loan_account    UUID REFERENCES accounts(account_id),
    score        INT,
    decided_by   UUID REFERENCES customers(customer_id),
    decision_note TEXT,
    created_ts   TIMESTAMPTZ NOT NULL DEFAULT now(),
    disbursed_ts TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS loans_customer_idx ON loans (customer_id);

CREATE TABLE IF NOT EXISTS loan_schedule (
    loan_id   UUID NOT NULL REFERENCES loans(loan_id),
    n         INT NOT NULL,
    due_date  DATE NOT NULL,
    principal NUMERIC(20,4) NOT NULL,
    interest  NUMERIC(20,4) NOT NULL,
    paid_ts   TIMESTAMPTZ,
    late_fee_charged BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (loan_id, n)
);
CREATE INDEX IF NOT EXISTS loan_schedule_due_idx ON loan_schedule (due_date) WHERE paid_ts IS NULL;

CREATE TABLE IF NOT EXISTS overdraft_accruals (
    account_id UUID NOT NULL REFERENCES accounts(account_id),
    accrual_date DATE NOT NULL,
    amount NUMERIC(20,6) NOT NULL,
    posted BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (account_id, accrual_date)
);

INSERT INTO loan_products (name, apr, min_amount, max_amount, min_term, max_term,
    origination_fee_pct, late_fee, min_score, auto_approve_score)
VALUES ('Starter Loan', 0.12, 100, 5000, 3, 12, 0.01, 10, 500, 650)
ON CONFLICT (name) DO NOTHING;

INSERT INTO loan_products (name, apr, min_amount, max_amount, min_term, max_term,
    origination_fee_pct, late_fee, min_score, auto_approve_score)
VALUES ('Growth Loan', 0.09, 1000, 50000, 6, 36, 0.015, 25, 620, 800)
ON CONFLICT (name) DO NOTHING;
