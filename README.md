# Bank

A standalone consumer + business bank for in-game currency (BCR). It has its own database,
ledger, worker and deploy. It shares nothing at runtime with the Exchange; the only link is the
signed partner API in `app/api/rails_api.py` (`/rail/v1/*`), which the Exchange's `BankAdapter`
calls.

Live at https://bank.installe.us (behind nginx basic auth while login is still the prototype).

## Layout

| Path | What |
|---|---|
| `app/services/ledger.py` | The only code that writes postings or balances. Balanced, append-only, idempotent. |
| `app/services/accounts.py` | Accounts, access control, transfers, daily limits, 2FA step-up. |
| `app/services/business.py` | Orgs, roles, maker-checker approvals, invoices, payroll, API keys. |
| `app/services/cards.py` | Virtual cards, authorize / capture / void / refund, checkouts. |
| `app/services/lending.py` | Loan products, scoring, schedule, autopay, late fees, payoff, write-off. |
| `app/services/rails.py` | Rail contract, deposits, withdrawals (ambiguous = held, never refunded). |
| `app/services/jobs.py`, `app/worker.py` | Interest, schedules, statements, reconciliation; singleton worker. |
| `app/api/` | HTTP routes. `admin.py` is role-gated; `rails_api.py` is HMAC-gated. |
| `migrations/` | Idempotent SQL, replayed on every boot in filename order. |

## Run, test, operate

```
docker compose up -d --build            # postgres + api (127.0.0.1:8210) + worker
docker compose exec api python -m app.cli make-admin <handle>
scripts/backup.sh                       # daily via /etc/cron.d/bank-backup, keeps 14 days
```

Tests need a Postgres database literally named `bank_test`:

```
BANK_DATABASE_URL=postgresql+asyncpg://USER:PW@HOST:PORT/bank_test pytest -q
```

Config is in `.env` (never committed). Key settings: `BANK_DEV_LOGIN` (prototype login, turn off
in production), `BANK_DISCORD_CLIENT_ID/SECRET` + `BANK_ADMIN_DISCORD_IDS` (real login),
`BANK_STEP_UP_THRESHOLD` (default 500).

## Invariants worth knowing before you change anything

* Every journal sums to zero. The database enforces it at commit, and rejects UPDATE/DELETE on
  postings and journals. Corrections are new journals (`reverse_journal`).
* `account_balances` is a cache. `jobs.reconcile` compares it with the postings daily and writes
  `reconcile.drift` to the audit log; the admin Health box shows the count.
* Anything with an idempotency key can be retried safely. Do not invent a new money path that
  skips `post_journal`.
* Failed-attempt counters (CVV, 2FA) are written on a second connection. Never hold a row lock
  on the same row in the request transaction, or the request deadlocks against itself.
* Withdrawals: a definitive rail failure reverses; an ambiguous one (timeout, 5xx) is `held`
  for a person to resolve. The money may already have left.
* Migrations replay on every boot: no `;` or `:word` inside string literals, and never widen a
  CHECK in a later file than the one that defines it.

## Connecting the Exchange

1. As a bank admin, create the partner (the secret is shown once):
   Admin tab → "New partner rail client", e.g. id `exchange`, webhook `https://market.installe.us/...`
   (https only, public address only). Note the settlement account id it returns.
2. On the Exchange, set `BANK_RAIL_URL=https://bank.installe.us`, `BANK_RAIL_CLIENT_ID=exchange`,
   `BANK_RAIL_SECRET=<secret>` (Doppler), then register the source (kept disabled until ready):
   ```sql
   INSERT INTO treasury_sources (source_key, display_name, adapter_class, enabled,
                                 counts_toward_solvency, sort_order)
   VALUES ('bank', 'Bank (bank.installe.us)',
           'app.services.treasury_adapters.bank_adapter.BankAdapter', FALSE, TRUE, 20)
   ON CONFLICT (source_key) DO NOTHING;
   ```
   The adapter class is already in `registry.py`. Flip `enabled` when the secret is set.
3. Deposits: a bank customer pays the settlement account with their Exchange reference as the
   memo; the adapter sees it through `list_transactions`. Payouts use the idempotency key the
   Exchange passes, so an admin retry of an ambiguous payout cannot pay twice.

Note the Exchange also needs a user-facing flow (a "link bank account" field, the deposit
reference convention, and a deposit poller like the Meridian one). That is not built yet.

## DC Treasury (the in-game economy)

Same upstream API and conventions as the Exchange's integration, but the bank has its own client
(`app/services/dc_treasury.py`) and **its own DC firm account and API token**. Do not point it at
the Exchange's firm: both services would see each other's deposits, and the bank would park or
mis-credit the Exchange's traffic.

Enable it by setting these in `.env`, then `docker compose up -d` (api and worker both read them):

```
BANK_DC_TOKEN=<JWT for the bank's firm>
BANK_DC_ACCOUNT_ID=<account id that receives deposits>
BANK_DC_FIRM_NAME=<firm name customers pay, shown in the link instructions>
# optional, if payouts come from a different firm than deposits land in (as on the Exchange):
BANK_DC_PAYOUT_TOKEN=
BANK_DC_PAYOUT_ACCOUNT_ID=
# optional: BANK_DC_INBOUND_SINCE=<ISO time>  BANK_DC_LINK_COOLDOWN_HOURS=24
```

* **Deposits:** the worker polls the account feed every 20s (page-numbered, newest first, deduped
  on `txnId`). The first poll after enabling only sets a watermark: nothing from before that is
  ever credited (override with `BANK_DC_INBOUND_SINCE` on purpose). A payment is credited to
  (1) an account number in its memo, which also lets players pay a business in-game, otherwise
  (2) the sender's verified Minecraft account's checking, otherwise (3) it is parked in Admin ->
  Unmatched deposits.
* **Linking:** Security tab -> Minecraft account. The customer needs 2FA, pays a unique 2-decimal
  amount from their Minecraft account, and the poller links the sender. That payment is credited to
  them. One Minecraft account can belong to one customer. Unlinking needs a 2FA code.
* **Withdrawals:** only to the verified Minecraft account (the client cannot choose a
  destination), and a freshly linked account has a 24h cool-down. A 4xx from DC reverses the
  withdrawal; a timeout, 5xx or 409 is `held` for an admin, because the money may have moved.
* **Check it:** Admin -> Health shows balance, linked count and unmatched count, and
  `GET /admin/dc/status` returns the same.
* Token rotation is not automated (the Exchange stores rotated tokens in its DB). If the token is
  rotated, update `.env` and restart.

## Not built yet

* Real login: Discord OAuth is implemented but untested against Discord (no credentials yet).
* Per-IP limits only throttle the public card endpoint; all other limits are per account or key.
* The Exchange side still needs a user-facing flow (a "link bank account" field, the deposit
  reference convention and a deposit poller like the Meridian one).
