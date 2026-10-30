from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

PLACEHOLDER_SECRETS = {"", "changeme", "change-me", "secret", "your-secret-here"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "dev"
    database_url: str = "postgresql://docairag:docairag@localhost:5432/docairag"
    owner_password: str = ""
    jwt_secret: str = ""
    token_ttl_minutes: int = 60 * 24

    # Celery / Redis
    redis_url: str = "redis://localhost:6379/0"
    celery_always_eager: bool = False

    # Raw object storage: "local" (directory) or "r2" (S3-compatible via boto3)
    storage_backend: str = "local"
    local_storage_dir: str = "./data/objects"
    r2_endpoint: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    r2_bucket: str = ""

    # Ingestion limits
    max_upload_bytes: int = 25_000_000
    max_fetch_bytes: int = 10_000_000

    @property
    def sqlalchemy_url(self) -> str:
        """DATABASE_URL normalised to the psycopg (v3) driver for SQLAlchemy."""
        url = self.database_url
        if url.startswith("postgresql://"):
            return url.replace("postgresql://", "postgresql+psycopg://", 1)
        return url

    def validate_secrets(self) -> None:
        """Fail clearly when secrets are unset/placeholder outside the test env."""
        if self.app_env == "test":
            return
        if self.jwt_secret.strip().lower() in PLACEHOLDER_SECRETS:
            raise RuntimeError("JWT_SECRET is unset or a placeholder; set a strong secret")
        if self.owner_password.strip().lower() in PLACEHOLDER_SECRETS:
            raise RuntimeError("OWNER_PASSWORD is unset or a placeholder; set a real password")


@lru_cache
def get_settings() -> Settings:
    return Settings()
