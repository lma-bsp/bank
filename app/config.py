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
    allow_private_webhooks: bool = False  # tests only
    trusted_proxies: str = "127.0.0.1,172.17.0.1,172.18.0.1"

    model_config = {"env_prefix": "BANK_"}


settings = Settings()
