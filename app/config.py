"""Settings from environment variables and .env. Environment variables win."""

from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    # extra="ignore": .env also holds the Docker Compose passwords, which the app never uses.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    gemini_api_key: SecretStr = SecretStr("")
    gemini_model: str = "gemini-3.1-flash-lite"
    gemini_backup_model: str = ""
    gemini_thinking_level: Literal["minimal", "low", "medium", "high", "xhigh"] = "medium"
    gemini_timeout_seconds: float = Field(default=15, gt=0)
    gemini_max_attempts: int = Field(default=2, ge=1, le=5)
    # Write the SQL while still checking whether the question is clear. Answers come sooner, for
    # one wasted call when the question turns out to be unclear.
    write_sql_ahead: bool = True

    allow_sign_up: bool = True
    # Set to true behind HTTPS. A browser then never sends the sign-in over plain HTTP.
    secure_cookie: bool = False
    questions_per_hour: int = Field(default=60, ge=1)
    all_accounts_questions_per_day: int = Field(default=2000, ge=1)
    # Shared data is shown to everyone, so a site that strangers can join should not allow it.
    allow_sharing: bool = True
    questions_per_hour_per_address: int = Field(default=1000, ge=1)
    # Behind a proxy: the header in which it passes on the visitor's address. It must be one that
    # the proxy always sets itself. Otherwise visitors could write any address into it.
    client_address_header: str = ""
    api_docs: bool = True
    # For a public demo: visitors may try the demo data without an account.
    allow_guests: bool = False
    guest_questions_per_hour: int = Field(default=15, ge=1)
    all_guests_questions_per_day: int = Field(default=150, ge=1)

    database_url: SecretStr = SecretStr(
        "postgresql://assistant_ro:assistant_ro_dev@127.0.0.1:5433/shop"
    )
    import_database_url: SecretStr = SecretStr(
        "postgresql://assistant_import:assistant_import_dev@127.0.0.1:5433/shop"
    )
    # 0: no limit of its own. Then only max_database_mb decides how large an import can be.
    import_max_mb: int = Field(default=0, ge=0)
    import_max_rows: int = Field(default=0, ge=0)
    # Reads uploads in a separate process that may use this much memory. 0 switches it off.
    import_memory_mb: int = Field(default=0, ge=0)
    import_max_seconds: int = Field(default=3600, ge=1)  # for reading in that separate process
    max_datasets_per_account: int = Field(default=100, ge=1)
    max_database_mb: int = Field(default=20_000, ge=1)
    # Set to false where strangers can sign up. They could otherwise reach the server's network.
    import_from_private_addresses: bool = True
    allowed_tables: Annotated[tuple[str, ...], NoDecode] = (
        "categories",
        "products",
        "customers",
        "orders",
        "order_items",
    )
    database_wait_seconds: float = Field(default=5, gt=0)
    statement_timeout_ms: int = Field(default=15_000, ge=100)
    max_rows: int = Field(default=200, ge=1)

    @property
    def largest_import_mb(self) -> int:
        return self.import_max_mb or self.max_database_mb

    @field_validator("allowed_tables", mode="before")
    @classmethod
    def split_table_names(cls, value: object) -> object:
        if isinstance(value, str):
            return tuple(name.strip() for name in value.split(",") if name.strip())
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
