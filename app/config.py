from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql+asyncpg://bank:bank@postgres:5432/bank"
    environment: str = "prod"
    currency: str = "BCR"
    public_url: str = "https://bank.installe.us"

    # Login. Discord OAuth is used when client id/secret are set. dev_login lets anyone sign
    # in by name and must only be on behind another gate (nginx basic auth).
    discord_client_id: str = ""
    discord_client_secret: str = ""
    dev_login: bool = False
    session_ttl_hours: int = 24 * 7
    admin_discord_ids: str = ""  # comma separated; these accounts get role=admin on login

    # Step-up: transfers/withdrawals at or above this need a TOTP confirmation.
    step_up_threshold: str = "500"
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
    dc_link_cooldown_hours: int = 24
    # Safeguards for sharing a firm with another service (the Exchange):
    dc_ignore_memo_prefixes: str = "Auto-sweep"  # comma separated; those payments are not ours
    dc_ignore_payers: str = ""  # comma separated Minecraft UUIDs whose payments are never credited
    dc_autocredit_max: str = (
        "10000"  # larger inbound payments are parked for a person, never auto-credited
    )
    dc_allow_with_dev_login: bool = False  # refuse to move real money behind the prototype login  # a freshly linked Minecraft account cannot be paid out to yet
    allow_private_webhooks: bool = False  # tests only
    trusted_proxies: str = "127.0.0.0/8,172.16.0.0/12"

    model_config = {"env_prefix": "BANK_"}


settings = Settings()
