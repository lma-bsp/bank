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
in production), `BANK_DISCORD_*` + `BANK_ADMIN_DISCORD_IDS` (real login, below),
`BANK_STEP_UP_THRESHOLD` (default 500).

## Login and 2FA (same as the Exchange)

Discord OAuth with the Exchange's Discord application, then a 6-digit code that the Exchange's bot
DMs to the user. No session exists until the code is entered. Codes expire after 5 minutes. Each
code allows 5 wrong tries, and a user gets at most 3 codes per 10 minutes. The same DM codes
confirm payments and withdrawals at or above `BANK_STEP_UP_THRESHOLD` to other people, invoice
payments over it, and Minecraft unlinking. Code is in `app/api/auth_routes.py`,
`app/services/twofa.py` and `app/services/discord.py`.

```
BANK_DISCORD_CLIENT_ID=<Exchange DISCORD_CLIENT_ID>
BANK_DISCORD_CLIENT_SECRET=<Exchange DISCORD_CLIENT_SECRET>
BANK_DISCORD_BOT_TOKEN=<Exchange DISCORD_BOT_TOKEN>
BANK_DISCORD_GUILD_ID=<Exchange DISCORD_GUILD_ID>              # with the next line: blacklist gate
BANK_DISCORD_BLACKLIST_ROLE_ID=<Exchange DISCORD_BLACKLIST_ROLE_ID>
BANK_ADMIN_DISCORD_IDS=<your discord id>
BANK_DEV_LOGIN=false
```

* In the Discord developer portal (the Exchange's app → OAuth2 → Redirects), add
  `https://bank.installe.us/auth/discord/callback`.
* The bank sends DMs over the REST API only and never opens a gateway connection, so it does not
  interfere with the Exchange's running bot. A user must share a server with the bot and allow DMs
  from server members, the same as on the Exchange.
* The blacklist role is checked live at login, where it fails closed if Discord can't be reached.
  It is checked again on `/auth/me`, cached for 5 minutes, and a blacklisted user is signed out
  everywhere.
* Differences from the Exchange, on purpose: the OAuth state is also bound to the browser by a
  cookie, the code hash is salted with the challenge id, and resent codes still count towards the
  resend limit. (The Exchange deletes them, so its limit never triggers.)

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

Same upstream API and conventions as the Exchange's integration, with its own client
(`app/services/dc_treasury.py`) reading `BANK_DC_*`.

### Sharing the Exchange's firm: what was decided and what protects it

The Exchange's tokens are being reused. Which one matters:

* **Do not use the Exchange's deposit firm (TSEInvestmentBank, account 103837).** The Exchange
  credits any payment there from a payer it recognises, so a payment meant for the bank would be
  credited by both systems and real money would be created.
* **Use the payout firm instead (TSEGovtBank, account 112277, the `TSEGOVTBANK_API` token).** The
  Exchange only reads it for reserve movements, so a bank deposit is not double credited. The
  bank both receives deposits in it and pays withdrawals from it.

Because those funds belong to the Exchange's reserves, the bank enforces these in code:

* **Withdrawals are backed.** A withdrawal over this rail can never exceed what was credited
  through it minus what was already withdrawn (`rails.rail_backing`). Loans, interest and test
  deposits create bank balances that cannot be cashed out of the shared pool.
* **The rail refuses to start while `BANK_DEV_LOGIN` is on** (prototype login lets anyone who
  reaches the site sign in as any user, admin included). Override only with
  `BANK_DC_ALLOW_WITH_DEV_LOGIN=true`, which you should not do.
* **Foreign traffic is skipped:** payments whose memo starts with `BANK_DC_IGNORE_MEMO_PREFIXES`
  (default `Auto-sweep`, the Exchange's own sweeps) or come from `BANK_DC_IGNORE_PAYERS` are never
  credited, parked or used for linking.
* **Big deposits are parked:** anything over `BANK_DC_AUTOCREDIT_MAX` (default 10000) is never
  auto-credited; an admin has to assign it. This keeps the Exchange's reserve movements out.
* A rotated token on the Exchange side invalidates the copy in the bank's `.env`. Update it and
  restart if DC calls start failing with 401.

### Turning it on

Preconditions: real login is configured and `BANK_DEV_LOGIN` is off. Then set in `.env` and run
`docker compose up -d` (api and worker both read them):

```
BANK_DC_TOKEN=<TSEGOVTBANK_API token>
BANK_DC_ACCOUNT_ID=112277
BANK_DC_FIRM_NAME=TSEGovtBank
# optional: BANK_DC_IGNORE_PAYERS=<uuid,uuid>  BANK_DC_AUTOCREDIT_MAX=10000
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

* Real login: Discord OAuth and DM 2FA are tested with Discord faked. Nothing has run against
  real Discord yet.
* Per-IP limits only throttle the public card endpoint; all other limits are per account or key.
* The Exchange side still needs a user-facing flow (a "link bank account" field, the deposit
  reference convention and a deposit poller like the Meridian one).
