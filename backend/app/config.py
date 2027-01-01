from limits import parse, parse_many
from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_version: str = "0.1.0"
    frontend_origin: str = "http://localhost:5173"
    # Docker Compose passes MONGO_URI, local .env files use MONGODB_URL.
    mongodb_url: str = Field(
        default="mongodb://localhost:27017",
        validation_alias=AliasChoices("MONGO_URI", "MONGODB_URL"),
    )
    mongodb_database: str = "tartarus"
    upload_dir: str = "uploads"
    results_dir: str | None = None
    max_upload_size: int = Field(default=20 * 1024 * 1024, gt=0)
    analyzer_max_workers: int = Field(default=8, gt=0)
    redis_url: str = Field(
        default="redis://localhost:6379/0",
        validation_alias=AliasChoices("REDIS_URL", "redis_url"),
    )
    upload_rate_limit: str = "10/10minutes"
    read_rate_limit: str = "120/minute"
    max_queue_length: int = Field(default=50, gt=0)

    @field_validator("upload_rate_limit", "read_rate_limit")
    @classmethod
    def validate_limit(cls, rule: str) -> str:
        item = parse(rule)
        if item.amount < 1 or item.get_expiry() < 1 or len(parse_many(rule)) != 1:
            raise ValueError("Expected one positive rate limit")
        return rule

    job_timeout_seconds: int = Field(default=300, gt=0)
    default_tool_timeout_seconds: float = Field(default=30.0, gt=0)

    upload_password_key: SecretStr | None = None

    # Retention: how long uploads and results live, and how often cleanup runs.
    submission_ttl_seconds: int = Field(default=24 * 60 * 60, gt=0)
    cleanup_interval_seconds: int = Field(default=300, gt=0)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )


settings = Settings()
