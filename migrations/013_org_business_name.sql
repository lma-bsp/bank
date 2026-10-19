-- In-game company (DC firm) name for a business, as on the Exchange (business_account_name).
-- Stored and shown only; deposits are not routed by it (see dc_treasury.route).
ALTER TABLE orgs ADD COLUMN IF NOT EXISTS business_name TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS orgs_business_name_lower
    ON orgs (LOWER(business_name)) WHERE business_name IS NOT NULL;
