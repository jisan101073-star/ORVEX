from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    supabase_url: str = ""
    supabase_anon_key: str = ""
    firebase_service_account_json: str = ""
    firebase_database_url: str = ""
    storage_dir: Path = Path("./storage")
    allowed_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    max_upload_bytes: int = 20 * 1024 * 1024
    max_zip_files: int = 100
    max_uncompressed_bytes: int = 50 * 1024 * 1024

    # Private Supabase Storage is used for bot archives that must survive service restarts.
    supabase_service_role_key: str = ""
    supabase_storage_bucket: str = "orvex-bots"

    # Render API provisions one isolated web service per bot (runtime/ folder in this repo).
    render_api_key: str = ""
    render_owner_id: str = ""
    render_repo: str = "https://github.com/jisan101073-star/ORVEX"
    render_branch: str = "main"
    render_root_dir: str = "runtime"
    render_region: str = "singapore"
    render_plan: str = "free"

    # Shared secret derives a unique, bot-scoped runtime download token.
    runtime_shared_secret: str = ""
    public_api_url: str = ""

    @property
    def cors_origins(self) -> list[str]:
        return [origin.strip() for origin in self.allowed_origins.split(",") if origin.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
