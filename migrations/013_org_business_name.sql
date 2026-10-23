-- The company's in-game alias (DC firm name) for a business, as on the Exchange
-- (business_account_name). Required by the app for every business (business.require_alias), routes
-- "Business payment: ALIAS -> <bank firm>" deposits (dc_treasury.route) and is where business DC
-- withdrawals are paid. Nullable only for businesses created before it was required.
ALTER TABLE orgs ADD COLUMN IF NOT EXISTS business_name TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS orgs_business_name_lower
    ON orgs (LOWER(business_name)) WHERE business_name IS NOT NULL;
