-- Off: others can't pay this customer by @handle and see "private" instead of the handle.
ALTER TABLE customers ADD COLUMN IF NOT EXISTS visible BOOLEAN NOT NULL DEFAULT TRUE;
