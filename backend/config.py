"""KinDesk configuration loaded from environment / .env with the KINDESK_ prefix."""
from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_AUTH_PASSPHRASE = "change-me-household-passphrase"
MIN_PASSPHRASE_LENGTH = 8


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="KINDESK_",
        env_file=".env",
        extra="ignore",
    )

    # --- Server ---
    host: str = "0.0.0.0"
    port: int = 8770

    # --- Vault & auth ---
    data_dir: str = str(_PROJECT_ROOT / "data")
    auth_passphrase: str = DEFAULT_AUTH_PASSPHRASE
    auth_disabled: bool = False
    cookie_secure: bool = False
    enable_api_docs: bool = False
    session_secret: str = ""
    session_max_age_seconds: int = 2592000

    # --- LLM router tiers (live health probes arrive in M2) ---
    primary_llm_url: str = "http://127.0.0.1:8010/v1"
    primary_llm_model: str = "medgemma-2-26B-A4B-it"
    primary_connect_timeout: float = 8.0
    secondary_llm_url: str = "http://127.0.0.1:8103/v1"
    secondary_llm_model: str = "medgemma-2-26b-a4b"
    secondary_connect_timeout: float = 4.0
    chat_fallback_llm_url: str = ""
    chat_fallback_llm_model: str = "medpsy-4b"
    chat_fallback_connect_timeout: float = 5.0
    fallback_llm_url: str = "http://127.0.0.1:11434/v1"
    fallback_llm_model: str = "gemma4:e4b"
    fallback_connect_timeout: float = 5.0

    @property
    def db_path(self) -> Path:
        return Path(self.data_dir) / "kindesk.db"
