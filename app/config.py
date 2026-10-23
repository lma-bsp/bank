from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql+asyncpg://bank:bank@postgres:5432/bank"
    # Owner connection, used only to replay migrations and to maintain the runtime role. When
    # set, database_url should be the low-privilege `bank_app` role (db.ensure_app_role), which
    # cannot drop tables or disable the ledger's append-only triggers.
    database_url_admin: str = ""
    app_db_password: str = ""  # password given to the bank_app role (compose passes it)
    environment: str = "prod"
    # Keyed hashing of card numbers and CVVs at rest (base64, 32 bytes). Cards cannot be issued
    # or charged without it. Losing it means every issued card stops working.
    card_key: str = ""
    mojang_api_base: str = "https://sessionserver.mojang.com"  # Minecraft uuid -> username
    currency: str = "BCR"
    public_url: str = "https://bank.installe.us"

    # Login, same as the Exchange: Discord OAuth (the Exchange's app), then a 6-digit code DM'd
    # by the Exchange's bot. dev_login lets anyone sign in by name and must never be on in prod
    # (nothing in front of the app gates it any more).
    discord_client_id: str = ""
    discord_client_secret: str = ""
    discord_bot_token: str = ""  # sends 2FA codes over Discord's REST API (no gateway)
    discord_api_base: str = "https://discord.com/api/v10"
    discord_guild_id: str = ""  # with blacklist_role_id: that role cannot sign in
    discord_blacklist_role_id: str = ""
    discord_member_cache_seconds: int = 300
    dev_login: bool = False
    session_ttl_hours: int = 24 * 7
    admin_discord_ids: str = ""  # comma separated; these accounts get role=admin on login
    auth_rate_per_minute: int = 20  # per client IP on the login endpoints

    # Support tickets (app/services/support.py, app/support_bot.py). The panel lives in a guild
    # channel found by id, else by name (created if missing). Staff are bank admins plus anyone
    # holding one of these Discord roles (comma separated); they are added to every ticket thread.
    support_channel_id: str = ""
    support_channel_name: str = "bank_support"
    support_staff_role_ids: str = ""

    # Step-up: transfers/withdrawals at or above this need a code DM'd on Discord.
    step_up_threshold: str = "500"
    # One admin step-up code unlocks customer drill-downs for this long (per session).
    admin_view_minutes: int = 15
    # DC Treasury (the in-game economy API). The bank uses its OWN firm and key, never the
    # Exchange's. The rail turns on when token and account id are both set.
    dc_base_url: str = "https://api.democracycraft.net/economy"
    dc_token: str = ""
    dc_account_id: str = ""  # account that receives deposits
    dc_payout_token: str = ""  # optional: separate firm that pays withdrawals
    dc_payout_account_id: str = ""
    dc_firm_name: str = ""  # shown to customers when they pay in
    dc_inbound_since: str = (
        ""  # ISO time; default = first poll after enabling (never credit history)
    )
    # Safeguards for sharing a firm with another service (the Exchange):
    dc_ignore_memo_prefixes: str = "Auto-sweep"  # comma separated; those payments are not ours
    dc_ignore_payers: str = ""  # comma separated Minecraft UUIDs whose payments are never credited
    # The Exchange's own traffic on the shared firm, recorded on its partner settlement account
    # (rails.record_exchange_move) instead of being credited to anyone. Memo prefixes, comma
    # separated: sweeps in from TSEInvestmentBank, and the Exchange's outbound treasury actions.
    dc_exchange_in_prefixes: str = "Auto-sweep deposit"
    dc_exchange_out_prefixes: str = "TSE withdrawal,TSEGovtBank Reserve,Business withdrawal"
    dc_allow_with_dev_login: bool = False  # refuse to move real money behind the prototype login
    # Firms whose DC balance the admin Treasury tab shows, read only (never used for payouts):
    # "Name:accountId:token,..." e.g. TSEInvestmentBank:103837:<token>
    dc_watch_firms: str = ""
    # Balance notes (app/notecodec.py): every DC payout's memo is an encrypted snapshot of the
    # player's balances. Off while note_key is empty. Losing the key makes every note unreadable.
    note_key: str = ""  # base64, 32 bytes: python app/notecodec.py new-key
    note_key_id: int = 1
    dc_memo_max: int = 120  # longest memo DC accepts; longer notes are split over 0.01 payouts
    # The Exchange's partner API for BANK. (app/services/exchange_client.py): links, pulls,
    # collateral consents and loan obligations. Off while url or secret is empty. The secret is
    # BANK.'s own (BANK. -> Exchange); the Exchange signs its calls to /rail/v1 with the
    # rail_clients secret instead.
    exchange_api_url: str = ""  # e.g. https://exchange.installe.us
    exchange_client_id: str = "bank"
    exchange_secret: str = ""
    exchange_public_url: str = ""  # where customers affirm consents; default exchange_api_url
    # The Exchange's maintenance margin (its lending_config external_obligations); a secured
    # product's max_ltv must stay below 1 minus this.
    exchange_maintenance_margin: str = "0.25"
    allow_private_webhooks: bool = False  # tests only
    trusted_proxies: str = "127.0.0.0/8,172.16.0.0/12"

    model_config = {"env_prefix": "BANK_"}


settings = Settings()
