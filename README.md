# Bank

A standalone consumer + business bank for in-game currency (BCR). It has its own database,
ledger, worker and deploy. It shares nothing at runtime with the Exchange; the only link is the
signed partner API in `app/api/rails_api.py` (`/rail/v1/*`), which the Exchange's `BankAdapter`
calls.

Live at https://bank.installe.us. Login is Discord OAuth plus a 2FA code; nginx only terminates TLS.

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
| `app/services/support.py`, `app/support_bot.py` | Support tickets and the #bank_support Discord bot. |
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

Admin drill-down (a customer's or account's detail, history and the ledger CSV) is locked per
session: `POST /admin/view-unlock` with a step-up code opens it for `BANK_ADMIN_VIEW_MINUTES`
(default 15), `POST /admin/view-lock` closes it, and a locked call returns 428
`admin_view_locked`. List views are not gated.

Nginx on the host (`/etc/nginx/sites-enabled/bank-tls.conf`) only terminates TLS and proxies;
there is no basic auth any more. It serves the styled HTTP error pages itself, so they also show
while the app is down: edit `scripts/build_err_pages.py`, run it, then
`sudo cp err_html/*.html /var/www/bank-err/`. JSON routes (`/api`, `/admin`, `/auth`, `/rail`,
`/merchant`) are not intercepted, so the frontend and partners still get the app's error bodies.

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
* The bank sends DMs over the REST API. Its only gateway connection is the support bot (next
  section), which listens without touching anything the Exchange's bot owns. A user must share a
  server with the bot and allow DMs from server members, the same as on the Exchange.
* The blacklist role is checked live at login, where it fails closed if Discord can't be reached.
  It is checked again on `/auth/me`, cached for 5 minutes, and a blacklisted user is signed out
  everywhere.
* Differences from the Exchange, on purpose: the OAuth state is also bound to the browser by a
  cookie, the code hash is salted with the challenge id, and resent codes still count towards the
  resend limit. (The Exchange deletes them, so its limit never triggers.)

## Support tickets (#bank_support)

Ported from the Exchange's ticket system, without its requirement for an Exchange account. A
ticket belongs to a Discord user, so anyone in the guild can open one from the panel in
#bank_support. If that Discord id is a bank customer, the ticket is linked to them and carries a
snapshot of their accounts for staff. Customers can also open and answer tickets on the Support
tab, and admins work the queue in Admin → Tickets.

* Each ticket (`BNK-000001`) gets a private thread under #bank_support. The opener and all staff
  are added to it. Replies in the thread and on the web are the same conversation. Closing a ticket
  deletes its thread after 10 seconds, and when staff close it the opener gets a transcript by DM.
  "Close in 24h" is cancelled by any reply; otherwise the worker closes the ticket when it is due.
* Thread commands: `!close` (staff or the opener), and `!resolve`, `!reopen` and `!snapshot`
  (staff only).
* Staff means bank admins (`role='admin'` or `BANK_ADMIN_DISCORD_IDS`), anyone holding a role in
  `BANK_SUPPORT_STAFF_ROLE_IDS`, and anyone with Manage Threads in the guild.
* A user can have at most 5 open tickets. Bans (Admin → Tickets) are by Discord id.
* Everything the bank sends to Discord goes over REST from whichever process made the change.
  `app/support_bot.py` (compose service `support-bot`) is a gateway client on the **Exchange's
  bot token**, so Discord delivers every event to both bots. It stays out of the Exchange's way:
  its custom_ids all start with `bank_ticket_`, it acts only on bank ticket threads under
  #bank_support, it requests no members intent, and it has no command tree, so it can never
  overwrite the Exchange's slash commands. Don't add any of those things to it.
* The Exchange's speak gate (`DISCORD_SPEAK_GATE_ROLE_ID`, off as of 2026-10-22) would delete
  ticket-thread messages from members without its role. If it is ever turned on, exempt
  #bank_support threads there.

```
BANK_SUPPORT_CHANNEL_ID=            # optional; else found by name, or created (needs Manage Channels)
BANK_SUPPORT_CHANNEL_NAME=bank_support
BANK_SUPPORT_STAFF_ROLE_IDS=<role,role>   # e.g. the Exchange's SUPPORT_TICKET_CLOSER_ROLE_IDS
```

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

1. Create the partner (the secret is shown once). Either
   `docker compose exec api python -m app.cli ensure-exchange [webhook_url]`, or as an admin
   `POST /admin/exchange/ensure` `{"webhook_url": ...}` (step-up code). Both create client id
   `exchange` with a settlement account nicknamed "TSEInvestmentBank / Exchange" (adopting an
   orphaned one if it exists), print JSON with `account_id` and `number`, and are idempotent:
   later runs return `"created": false` and no secret. Webhooks are https only, public address
   only. (Admin tab → "New partner rail client" still creates arbitrary partners.)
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
* **The Exchange's own traffic is mirrored onto its account:** sweeps in from TSEInvestmentBank
  (memo prefixes `BANK_DC_EXCHANGE_IN_PREFIXES`, default `Auto-sweep deposit`) credit the
  `exchange` settlement account, and its outbound treasury actions (`BANK_DC_EXCHANGE_OUT_PREFIXES`,
  default `TSE withdrawal,TSEGovtBank Reserve,Business withdrawal`) debit it, even past zero. Each
  DC txn posts once (`rail_transactions` rail `dc_exchange`); they never count toward
  `rail_backing`, so customers can never withdraw the Exchange's money. A move that cannot post
  (no client yet, frozen account) stays `parked` and is retried while in the overlap window.
* **Exchange opening balance:** everything in TSEGovtBank before the bank's first credited deposit
  was the Exchange's. `docker compose exec api python -m app.cli backfill-exchange` posts that as
  one opening-balance journal, plus its own moves since (safe to re-run; `rails.exchange_opening`).
* **Foreign traffic is skipped:** other payments whose memo starts with
  `BANK_DC_IGNORE_MEMO_PREFIXES` (default `Auto-sweep`) or come from `BANK_DC_IGNORE_PAYERS` are
  never credited, parked or used for linking.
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
# optional: BANK_DC_INBOUND_SINCE=<ISO time>
```

* **Deposits:** the worker polls the account feed every 20s (page-numbered, newest first, deduped
  on `txnId`). The first poll after enabling only sets a watermark: nothing from before that is
  ever credited (override with `BANK_DC_INBOUND_SINCE` on purpose). A payment is credited to
  (1) an account number in its memo, which also lets players pay a business in-game, otherwise
  (2) for `Business payment: PAYER -> <our firm>`, the business whose company alias is PAYER
  (its first checking, "Operating"; case and spacing ignored), otherwise (3) the sender's verified
  Minecraft account's checking, otherwise (4) it is parked in Admin -> Unmatched deposits.
* **Linking:** Security tab -> Minecraft account. The customer needs 2FA, pays a unique 2-decimal
  amount from their Minecraft account, and the poller links the sender. That payment is credited to
  them. One Minecraft account can belong to one customer. Unlinking needs a 2FA code.
* **Withdrawals:** only to the verified Minecraft account (the client cannot choose a
  destination); it can be paid out as soon as it is linked. A business account's withdrawal goes
  to its company's in-game firm instead (`transferToFirm`, destination `firm:<alias>`, no balance
  note), fixed when requested and re-checked when paid. A 4xx from DC reverses the
  withdrawal; a timeout, 5xx or 409 is `held` for an admin, because the money may have moved.
* **Company alias:** every business must give its company's in-game name (`orgs.business_name`,
  the Exchange's `business_account_name`): 2-64 of `A-Za-z0-9 ._&'-`, no `->`, unique ignoring
  case, never our own or a watched firm's name, and never another player's linked Minecraft name.
  It is required to create a business and cannot be cleared. A business without one (created
  before this) can receive money but nothing leaves it (`409 business_name_required`) until an
  owner, admin member or bank admin sets it (Business tab, or Admin -> customer -> Businesses).
* **Check it:** Admin -> Health shows balance, linked count and unmatched count, and
  `GET /admin/dc/status` returns the same. `GET /admin/treasury` shows system, partner and
  liability balances, the DC float against `rails.rail_backing`, and the last reconcile;
  `GET /admin/treasury/reconcile` runs the ledger check on demand.
* **Watched firms (read-only):** `BANK_DC_WATCH_FIRMS=Name:accountId:token,...` (e.g.
  `TSEInvestmentBank:103837:<token>`) adds those firms' live DC balances to the treasury view.
  The tokens are only used for `getBalance`, never for payouts, and never appear in responses
  or logs. Results are cached 60s because they share the 100/min `getBalance` budget.
* Token rotation is not automated (the Exchange stores rotated tokens in its DB). If the token is
  rotated, update `.env` and restart.

### Balance notes (balances recorded in DC's own history)

With `BANK_NOTE_KEY` set, the memo of every payout to a player is an encrypted snapshot of every
account that player can use (own and business: number and balance), taken in the same transaction
as the debit. DC's payout history then records what the bank said each player held, which makes it
usable for disaster recovery, disputes and reconciliation. The code is in `app/notecodec.py`
(format, stdlib only, also the decoder script) and `app/services/notes.py`.

* **Turn on:** `python app/notecodec.py new-key` -> `BANK_NOTE_KEY=<it>` in `.env`, then
  restart. **Back the key up apart from the database backups**: without it no note can be read,
  and anyone who has it can read every note.
* **Weekly:** set on Admin -> Weekly balance note (on/off, weekday, hour UTC; off until an admin
  turns it on). Once per ISO week, as soon as that time has passed, each linked player whose own
  accounts hold more than 0 gets one 0.01 payout from checking carrying a fresh note. This is
  separate from withdrawals, which carry their own note. The player pays it, it is
  counted against the backing pool, and it is skipped if they can't cover it. Payouts our own
  rate limit holds back stay queued and go out on later ticks.
* **Too long:** a note that doesn't fit `BANK_DC_MEMO_MAX` characters (default 120, which is a
  guess: confirm DC's real limit with one live payout) goes out over extra 0.01 payouts, one per
  part, paid by the player. Each has its own journal, so a failed part reverses alone. Up to 3
  accounts fit two parts at 120.
* **Players** read their own notes on Security -> Bank notes (paste the memo). Only notes
  addressed to their linked Minecraft account open.
* **Reconciliation:** a daily job reads the payout account's outgoing history, decodes the notes
  and compares each balance with the ledger as of the note's time. Mismatches are audited
  (`note.mismatch`), stored in `note_checks` and shown on Admin -> Health. A mismatch can also be
  a race (another transaction that started earlier committing to the same account after the
  snapshot), so look at `note_checks.detail` before acting.
* **Recovery** (only DC's history and the key are needed):
  ```
  docker compose exec api python -m app.cli notes-export /tmp/feed.json   # or any machine with the DC token
  ./app/notecodec.py recover --key "$BANK_NOTE_KEY" feed.json   # latest balance per account number
  ./app/notecodec.py decode  --key "$BANK_NOTE_KEY" <memo> [<memo> ...]  # one note
  ```
  The export walks at most 5,000 payouts (50 pages); older notes need the raw API.

## Not built yet

* Real login: Discord OAuth and DM 2FA are tested with Discord faked. Nothing has run against
  real Discord yet.
* Per-IP limits only throttle the public card endpoint; all other limits are per account or key.
* The Exchange side still needs a user-facing flow (a "link bank account" field, the deposit
  reference convention and a deposit poller like the Meridian one).

## Security controls (review of 2026-10-19)

* **Every outflow has the same gates.** Transfers, withdrawals, checkout and invoice payments,
  account closes and scheduled payments all step up (a DM'd code) at or above
  `BANK_STEP_UP_THRESHOLD` when the money goes to someone else, and all of them queue for a second
  member when they leave an org account at or above its approval threshold. Only the org owner
  can change that threshold. New outflow paths must call `business.maybe_queue_for_approval` (it
  also refuses a business without its company alias) and `accounts.needs_step_up`.
* **Admin actions that move money or access are confirmed too.** Reversing a journal, resolving a
  held withdrawal or an unmatched deposit, freezing a customer or account, changing limits,
  approving or writing off a loan and creating a partner client return 202 with `retry: true`;
  the client repeats the same request with `X-Step-Up-Challenge` / `X-Step-Up-Code`. The code is
  bound to that exact method, path and body (`accounts.admin_step_up`). System and loan accounts
  cannot be frozen or paid.
* **Codes are budgeted.** Three per purpose per ten minutes, counting fresh challenges, not only
  resends.
* **A journal reverses once.** `reverse_journal` refuses a second reversal under another key.
* **Daily limits are checked after posting, under the balance row lock**, so concurrent requests
  cannot both slip under them.
* **Cards:** numbers and CVVs are stored only as HMACs keyed by `BANK_CARD_KEY` (32 bytes,
  base64). Cards issued before the key existed are converted at boot. Losing the key disables
  every card.
* **Minecraft linking names the account first.** The customer enters their username; a payment
  of the challenge amount from any other account (Mojang resolves the payer's uuid) is parked as
  unmatched and does not link.
* **Database role.** With `BANK_DATABASE_URL_ADMIN` set (compose does), migrations run as the
  owner and the app runs as `bank_app`, which can read and write rows but cannot drop tables,
  truncate the ledger or disable its append-only triggers. `BANK_APP_DB_PASSWORD` is its password.
* **Partner API:** each signature is accepted once (replays get 401), failed attempts are
  throttled per address, and a payout idempotency key reused with a different body gets 422. The
  same 422 applies to `/api/transfers`. The transaction feed never shows hidden customers' account
  numbers.
* **Statements** open only for someone signed in who can view the account.
* **Headers:** CSP, `X-Frame-Options: DENY`, `nosniff`, referrer and permissions policies, and
  `no-store` on API responses, set by the app. Backups in `/var/backups/bank` are mode 600.
* A deposit that cannot be credited (frozen destination) is parked instead of stalling the poll.
