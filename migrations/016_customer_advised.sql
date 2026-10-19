-- When the customer acknowledged the onboarding advisement (app.js advisementView). NULL until
-- they have: the console shows the advisement instead of the tabs until it is set.
ALTER TABLE customers ADD COLUMN IF NOT EXISTS advised_ts TIMESTAMPTZ;
