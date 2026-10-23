-- Loans secured by TSE holdings (disclosure only: nothing is frozen on the Exchange). The holder
-- assents here, affirms on the Exchange, and the Exchange's margin engine liquidates on an
-- uncured margin call and remits the proceeds to /rail/v1/loan-repayments.

-- consent_id is minted here and used by the Exchange as its own id (its page is
-- /bank-consent/{consent_id}). Lifecycle: bank_assented -> exchange_affirmed -> bound ->
-- released, or revoked / expired (30 days) before it is bound to a loan.
CREATE TABLE IF NOT EXISTS exchange_collateral_consents (
    consent_id     UUID PRIMARY KEY,
    customer_id    UUID NOT NULL REFERENCES customers(customer_id),
    link_id        UUID NOT NULL REFERENCES exchange_links(link_id),
    status         TEXT NOT NULL DEFAULT 'bank_assented',
    max_obligation NUMERIC(20,4) NOT NULL CHECK (max_obligation > 0),
    text_version   TEXT NOT NULL,
    text_sha256    TEXT NOT NULL,
    loan_id        UUID REFERENCES loans(loan_id),
    assented_ts    TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_ts     TIMESTAMPTZ NOT NULL DEFAULT now() + interval '30 days',
    affirmed_ts    TIMESTAMPTZ,
    bound_ts       TIMESTAMPTZ,
    released_ts    TIMESTAMPTZ,
    revoked_ts     TIMESTAMPTZ,
    CONSTRAINT exchange_consents_status_chk
        CHECK (status IN ('bank_assented', 'exchange_affirmed', 'bound', 'released', 'revoked',
                          'expired'))
);
CREATE INDEX IF NOT EXISTS exchange_consents_customer_idx
    ON exchange_collateral_consents (customer_id, assented_ts DESC);

ALTER TABLE loan_products ADD COLUMN IF NOT EXISTS collateral_kind TEXT NOT NULL DEFAULT 'none';
ALTER TABLE loan_products ADD COLUMN IF NOT EXISTS max_ltv NUMERIC(8,6);

ALTER TABLE loans ADD COLUMN IF NOT EXISTS collateral_kind TEXT NOT NULL DEFAULT 'none';
ALTER TABLE loans ADD COLUMN IF NOT EXISTS consent_id UUID REFERENCES exchange_collateral_consents(consent_id);
ALTER TABLE loans ADD COLUMN IF NOT EXISTS ltv_at_origination NUMERIC(10,6);
ALTER TABLE loans ADD COLUMN IF NOT EXISTS collateral_value_at_origination NUMERIC(20,4);
ALTER TABLE loans ADD COLUMN IF NOT EXISTS valuation_snapshot JSONB;
-- The obligation the Exchange holds for this loan: the last as_of_seq sent (monotonic), when and
-- what was last pushed, the highest remittance seq applied here, and the margin state the
-- Exchange answered with.
ALTER TABLE loans ADD COLUMN IF NOT EXISTS obligation_seq BIGINT NOT NULL DEFAULT 0;
ALTER TABLE loans ADD COLUMN IF NOT EXISTS obligation_synced_ts TIMESTAMPTZ;
ALTER TABLE loans ADD COLUMN IF NOT EXISTS obligation_synced_amount NUMERIC(20,4);
ALTER TABLE loans ADD COLUMN IF NOT EXISTS exchange_applied_payment_seq BIGINT NOT NULL DEFAULT 0;
ALTER TABLE loans ADD COLUMN IF NOT EXISTS margin_state JSONB;
CREATE UNIQUE INDEX IF NOT EXISTS loans_consent_uq ON loans (consent_id)
    WHERE consent_id IS NOT NULL AND status IN ('pending', 'active', 'delinquent');

-- Placeholder terms: inactive, never auto-approved. An admin sets real terms and max_ltv
-- (Admin > Settings > Loan products) and activates it.
INSERT INTO loan_products (name, apr, min_amount, max_amount, min_term, max_term,
    origination_fee_pct, late_fee, min_score, auto_approve_score, active, collateral_kind, max_ltv)
VALUES ('Secured (TSE)', 0.10, 100, 10000, 1, 12, 0, 0, 300, 100000, FALSE, 'tse', 0.5)
ON CONFLICT (name) DO NOTHING;
