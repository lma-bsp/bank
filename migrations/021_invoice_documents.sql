-- Invoice documents: receiver details (optionally imported from the DemocracyCraft company
-- docket), line items, an electronic signature sealed with a SHA-256 of the contents, and a
-- company logo on the issuing business. Admin-only for now (app/api/admin_invoices.py).
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS receiver_name TEXT;
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS receiver_firm TEXT;
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS receiver_docket_no TEXT;
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS receiver_docket_url TEXT;
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS receiver_details JSONB;
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS lines JSONB;
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS notes TEXT;
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS signed_by UUID REFERENCES customers(customer_id);
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS signed_name TEXT;
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS signed_ts TIMESTAMPTZ;
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS seal TEXT;
-- status is now draft | open | paid | void. Older rows are open/paid and have no signature.

ALTER TABLE orgs ADD COLUMN IF NOT EXISTS logo BYTEA;
ALTER TABLE orgs ADD COLUMN IF NOT EXISTS logo_type TEXT;
