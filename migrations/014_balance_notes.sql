-- Balance notes: the memo sent with a DC payout is an encrypted balance snapshot (app/notecodec.py).
-- purpose: 'withdrawal' (customer asked), 'balance_note' (weekly 0.01 statement),
-- 'note_part' (an extra 0.01 payout carrying part 2.. of a note that does not fit one memo).
ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS purpose TEXT NOT NULL DEFAULT 'withdrawal';
ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS memo TEXT;
ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS note_ts TIMESTAMPTZ;
ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS parent_id UUID REFERENCES withdrawals (withdrawal_id);
CREATE INDEX IF NOT EXISTS withdrawals_purpose_idx ON withdrawals (purpose, created_ts);

-- One row per note found in DC's payout history and compared with the ledger.
CREATE TABLE IF NOT EXISTS note_checks (
    rail_ref   TEXT PRIMARY KEY,           -- DC txnId of the note's first part
    note_ts    TIMESTAMPTZ NOT NULL,
    mc_uuid    TEXT NOT NULL,
    ok         BOOLEAN NOT NULL,
    detail     JSONB,
    checked_ts TIMESTAMPTZ NOT NULL DEFAULT now()
);
