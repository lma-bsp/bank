-- Support tickets, ported from the Exchange. A ticket belongs to a Discord user, not to a bank
-- customer: anyone in the guild can open one from #bank_support. customer_id is filled in when
-- that Discord id has signed in to the bank. Ids are BNK-000001 so they never look like the
-- Exchange's TKT- tickets.
CREATE SEQUENCE IF NOT EXISTS support_ticket_seq START 1;

CREATE TABLE IF NOT EXISTS support_tickets (
    ticket_id         TEXT PRIMARY KEY,
    opener_discord_id TEXT NOT NULL,
    opener_name       TEXT NOT NULL DEFAULT '',
    customer_id       UUID REFERENCES customers(customer_id),
    category          TEXT NOT NULL,
    priority          TEXT NOT NULL DEFAULT 'normal',
    status            TEXT NOT NULL DEFAULT 'open',
    subject           TEXT NOT NULL,
    source            TEXT NOT NULL DEFAULT 'web',
    context_snapshot  JSONB NOT NULL DEFAULT '{}'::jsonb,
    assigned_admin_id UUID REFERENCES customers(customer_id),
    created_ts        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_ts        TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_ts       TIMESTAMPTZ,
    closed_ts         TIMESTAMPTZ,
    discord_thread_id TEXT,
    -- "Close in 24h": the worker closes the ticket at pending_close_at unless someone writes
    -- in the thread first (which clears all three).
    pending_close_at      TIMESTAMPTZ,
    pending_close_by      TEXT,
    pending_close_by_name TEXT,
    search_tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', coalesce(subject, ''))) STORED
);
ALTER TABLE support_tickets DROP CONSTRAINT IF EXISTS support_ticket_category;
ALTER TABLE support_tickets ADD CONSTRAINT support_ticket_category
    CHECK (category IN ('account', 'deposit', 'withdrawal', 'transfer', 'card', 'loan',
                        'business', 'bug', 'other'));
ALTER TABLE support_tickets DROP CONSTRAINT IF EXISTS support_ticket_priority;
ALTER TABLE support_tickets ADD CONSTRAINT support_ticket_priority
    CHECK (priority IN ('low', 'normal', 'high', 'urgent'));
ALTER TABLE support_tickets DROP CONSTRAINT IF EXISTS support_ticket_status;
ALTER TABLE support_tickets ADD CONSTRAINT support_ticket_status
    CHECK (status IN ('open', 'in_progress', 'awaiting_user', 'resolved', 'closed'));
ALTER TABLE support_tickets DROP CONSTRAINT IF EXISTS support_ticket_source;
ALTER TABLE support_tickets ADD CONSTRAINT support_ticket_source
    CHECK (source IN ('web', 'discord'));

CREATE INDEX IF NOT EXISTS support_tickets_status ON support_tickets (status);
CREATE INDEX IF NOT EXISTS support_tickets_priority ON support_tickets (priority, created_ts DESC);
CREATE INDEX IF NOT EXISTS support_tickets_created ON support_tickets (created_ts DESC);
CREATE INDEX IF NOT EXISTS support_tickets_opener ON support_tickets (opener_discord_id);
CREATE INDEX IF NOT EXISTS support_tickets_customer ON support_tickets (customer_id)
    WHERE customer_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS support_tickets_thread ON support_tickets (discord_thread_id)
    WHERE discord_thread_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS support_tickets_search ON support_tickets USING GIN (search_tsv);
CREATE INDEX IF NOT EXISTS support_tickets_pending_close ON support_tickets (pending_close_at)
    WHERE pending_close_at IS NOT NULL;

-- author_discord_id is who wrote it on Discord or the web; author_customer_id only when that
-- person is a bank customer. System lines (status changes) carry the acting admin.
CREATE TABLE IF NOT EXISTS support_ticket_messages (
    message_id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    ticket_id          TEXT NOT NULL REFERENCES support_tickets(ticket_id) ON DELETE CASCADE,
    author_discord_id  TEXT,
    author_customer_id UUID REFERENCES customers(customer_id),
    author_name        TEXT NOT NULL DEFAULT '',
    author_role        TEXT NOT NULL,
    body               TEXT NOT NULL,
    created_ts         TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE support_ticket_messages DROP CONSTRAINT IF EXISTS support_message_role;
ALTER TABLE support_ticket_messages ADD CONSTRAINT support_message_role
    CHECK (author_role IN ('user', 'admin', 'system'));
CREATE INDEX IF NOT EXISTS support_ticket_messages_ticket
    ON support_ticket_messages (ticket_id, created_ts);

-- Keyed by Discord id: people without a bank account can be banned too.
CREATE TABLE IF NOT EXISTS support_ticket_bans (
    discord_id TEXT PRIMARY KEY,
    reason     TEXT NOT NULL DEFAULT '',
    banned_by  UUID REFERENCES customers(customer_id),
    banned_ts  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Small state the Discord side keeps: the #bank_support channel id, the panel message id.
CREATE TABLE IF NOT EXISTS bot_kv (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_ts TIMESTAMPTZ NOT NULL DEFAULT now()
);
