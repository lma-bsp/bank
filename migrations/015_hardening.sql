-- Security review hardening (2026-10-19).

-- Cards: the number is kept only as a keyed hash (app/services/cards.py, BANK_CARD_KEY). Existing
-- rows are converted once at boot (cards.backfill_pan_hashes) and their plaintext cleared.
ALTER TABLE cards ADD COLUMN IF NOT EXISTS pan_hash TEXT;
ALTER TABLE cards ALTER COLUMN pan DROP NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS cards_pan_hash_uq ON cards (pan_hash) WHERE pan_hash IS NOT NULL;

-- Idempotent requests remember what they were for, so a replay with a different body is refused
-- instead of silently answering with the first request's result.
CREATE TABLE IF NOT EXISTS idempotent_requests (
    scope        TEXT NOT NULL,
    idem_key     TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    response     JSONB NOT NULL,
    created_ts   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (scope, idem_key)
);
ALTER TABLE partner_payouts ADD COLUMN IF NOT EXISTS request_hash TEXT;

-- Partner API replay protection: a signature is accepted once within its timestamp window.
CREATE TABLE IF NOT EXISTS rail_request_log (
    client_id  TEXT NOT NULL,
    signature  TEXT NOT NULL,
    seen_ts    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (client_id, signature)
);
CREATE INDEX IF NOT EXISTS rail_request_log_seen_idx ON rail_request_log (seen_ts);

-- A link challenge names the Minecraft account it is for; a payment from any other account
-- cannot complete it (otherwise paying random amounts could hijack someone's pending link).
ALTER TABLE minecraft_link_challenges ADD COLUMN IF NOT EXISTS mc_username TEXT;
