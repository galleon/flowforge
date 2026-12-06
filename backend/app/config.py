from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FLOWFORGE_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://flowforge:flowforge@localhost:5432/flowforge"
    # Used to sign JWTs and to derive the key that encrypts stored secrets. CHANGE IN PRODUCTION.
    secret_key: str = "change-me-please-change-me-please"
    jwt_expire_minutes: int = 60 * 12
    cors_origins: list[str] = ["http://localhost:5173", "http://localhost:3000"]

    # First admin, created at start-up if no user exists.
    admin_email: str = "admin@flowforge.local"
    admin_password: str = "admin"

    # Timeouts when talking to services
    service_timeout_s: float = 30.0


@lru_cache
def get_settings() -> Settings:
    return Settings()
