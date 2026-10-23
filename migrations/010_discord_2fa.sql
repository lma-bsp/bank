-- Login and step-up 2FA, same as the Exchange: a 6-digit code DM'd by the Discord bot.
-- A session only authenticates once 2FA passed. Sessions from before this file are dropped
-- by the default (they were prototype logins).
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS twofa_verified BOOLEAN NOT NULL DEFAULT FALSE;

-- OAuth state: single use, 5 minutes.
CREATE TABLE IF NOT EXISTS oauth_states (
    state      TEXT PRIMARY KEY,
    created_ts TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_ts TIMESTAMPTZ NOT NULL DEFAULT now() + interval '5 minutes'
);

-- One row per code sent. A code is only accepted by the flow that minted it (purpose), so a
-- login code cannot approve a transfer and a transfer code cannot mint a session.
CREATE TABLE IF NOT EXISTS twofa_challenges (
    challenge_id TEXT PRIMARY KEY,
    customer_id  UUID NOT NULL REFERENCES customers(customer_id),
    discord_id   TEXT NOT NULL,
    code_hash    TEXT NOT NULL,
    purpose      TEXT NOT NULL,
    payload      JSONB NOT NULL DEFAULT '{}'::jsonb,
    context      TEXT NOT NULL DEFAULT '',
    attempts     INT NOT NULL DEFAULT 0,
    max_attempts INT NOT NULL DEFAULT 5,
    expires_ts   TIMESTAMPTZ NOT NULL,
    consumed_ts  TIMESTAMPTZ,
    created_ts   TIMESTAMPTZ NOT NULL DEFAULT now(),
    ip_address   TEXT,
    user_agent   TEXT,
    CONSTRAINT twofa_purpose_known
        CHECK (purpose IN ('login', 'transfer', 'withdrawal', 'invoice', 'minecraft_unlink',
                           'account_close', 'schedule', 'checkout'))
);
-- Keep the purpose list in step with twofa.STEP_UP on databases created before a purpose was
-- added (CREATE TABLE IF NOT EXISTS leaves the old constraint in place). Same file, so the
-- definition lives in one place.
ALTER TABLE twofa_challenges DROP CONSTRAINT IF EXISTS twofa_purpose_known;
ALTER TABLE twofa_challenges ADD CONSTRAINT twofa_purpose_known
    CHECK (purpose IN ('login', 'transfer', 'withdrawal', 'invoice', 'minecraft_unlink',
                       'account_close', 'schedule', 'checkout', 'admin_action',
                       'exchange_link', 'exchange_pull', 'exchange_consent'));
CREATE INDEX IF NOT EXISTS twofa_challenges_recent_idx
    ON twofa_challenges (customer_id, purpose, created_ts DESC);
