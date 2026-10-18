-- Bank ledger core. Idempotent; replayed on every boot.
-- Avoid semicolons and colon-words inside string literals (apply_schema splits on semicolons).

CREATE TABLE IF NOT EXISTS accounts (
    account_id   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_kind   TEXT NOT NULL,
    owner_id     TEXT,
    kind         TEXT NOT NULL,
    currency     TEXT NOT NULL DEFAULT 'BCR',
    status       TEXT NOT NULL DEFAULT 'active',
    allow_negative BOOLEAN NOT NULL DEFAULT FALSE,
    created_ts   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT accounts_kind_shape CHECK (kind ~ '^[a-z][a-z0-9_]*$'),
    CONSTRAINT accounts_owner_kind_shape CHECK (owner_kind ~ '^[a-z][a-z0-9_]*$')
);

CREATE TABLE IF NOT EXISTS journals (
    journal_id      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    kind            TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    memo            TEXT,
    reverses        UUID REFERENCES journals(journal_id),
    created_ts      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT journals_kind_shape CHECK (kind ~ '^[a-z][a-z0-9_]*$')
);

CREATE TABLE IF NOT EXISTS postings (
    posting_id  BIGSERIAL PRIMARY KEY,
    journal_id  UUID NOT NULL REFERENCES journals(journal_id),
    account_id  UUID NOT NULL REFERENCES accounts(account_id),
    amount      NUMERIC(20,4) NOT NULL,
    CONSTRAINT postings_nonzero CHECK (amount <> 0)
);
CREATE INDEX IF NOT EXISTS postings_account_idx ON postings (account_id, posting_id);
CREATE INDEX IF NOT EXISTS postings_journal_idx ON postings (journal_id);

CREATE TABLE IF NOT EXISTS account_balances (
    account_id UUID PRIMARY KEY REFERENCES accounts(account_id),
    balance    NUMERIC(20,4) NOT NULL DEFAULT 0,
    held       NUMERIC(20,4) NOT NULL DEFAULT 0,
    updated_ts TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT balances_held_nonneg CHECK (held >= 0)
);

-- Append-only: postings and journals can never be changed or removed.
CREATE OR REPLACE FUNCTION bank_forbid_mutation() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'ledger rows are append-only';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS postings_no_mutation ON postings;
CREATE TRIGGER postings_no_mutation BEFORE UPDATE OR DELETE ON postings
    FOR EACH ROW EXECUTE FUNCTION bank_forbid_mutation();

DROP TRIGGER IF EXISTS journals_no_mutation ON journals;
CREATE TRIGGER journals_no_mutation BEFORE UPDATE OR DELETE ON journals
    FOR EACH ROW EXECUTE FUNCTION bank_forbid_mutation();

-- Every journal must sum to zero, checked at commit.
CREATE OR REPLACE FUNCTION bank_check_journal_balanced() RETURNS trigger AS $$
DECLARE total NUMERIC;
BEGIN
    SELECT COALESCE(SUM(amount), 0) INTO total FROM postings WHERE journal_id = NEW.journal_id;
    IF total <> 0 THEN
        RAISE EXCEPTION 'journal % does not balance (sum=%)', NEW.journal_id, total;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS postings_balanced ON postings;
CREATE CONSTRAINT TRIGGER postings_balanced AFTER INSERT ON postings
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION bank_check_journal_balanced();
