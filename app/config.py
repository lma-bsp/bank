from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql+asyncpg://bank:bank@postgres:5432/bank"
    environment: str = "dev"
    currency: str = "BCR"

    model_config = {"env_prefix": "BANK_"}


settings = Settings()
