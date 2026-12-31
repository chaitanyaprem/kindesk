"""KinDesk configuration loaded from environment / .env with the KINDESK_ prefix."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from pydantic_settings import BaseSettings, SettingsConfigDict

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_AUTH_PASSPHRASE = "change-me-household-passphrase"
MIN_PASSPHRASE_LENGTH = 8

# pydantic's full boolean truthy set — anything narrower would let ``KINDESK_LOGOS_MODE=t``
# (or ``y``) through while still reading a stray ``.env``.
_TRUTHY_VALUES = frozenset({"1", "t", "true", "y", "yes", "on"})
_DOTENV_SUPPRESSION_ENV = ("KINDESK_DISABLE_DOTENV", "KINDESK_LOGOS_MODE")
_DOTENV_SUPPRESSION_FIELDS = ("disable_dotenv", "logos_mode")


def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY_VALUES
    return False


def _dotenv_suppressed(init_kwargs: dict[str, Any]) -> bool:
    """True when a ``.env`` in the CWD must not be read at all.

    The Logos core passes configuration explicitly and runs with a controlled CWD,
    so a stray ``.env`` there must never be able to override the engine's settings
    (docs/basecamp.md §2).

    ``os.environ`` is scanned case-insensitively because pydantic-settings looks env
    vars up case-insensitively too — ``kindesk_logos_mode=true`` suppresses the
    ``.env`` source exactly like ``KINDESK_LOGOS_MODE=true`` does.
    """
    for key, raw in os.environ.items():
        if key.upper() in _DOTENV_SUPPRESSION_ENV and _is_truthy(raw):
            return True
    return any(
        _is_truthy(init_kwargs.get(name)) or _is_truthy(init_kwargs.get(name.upper()))
        for name in _DOTENV_SUPPRESSION_FIELDS
    )


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="KINDESK_",
        env_file=".env",
        extra="ignore",
    )

    # --- Server ---
    host: str = "0.0.0.0"
    port: int = 8770

    # --- Logos mode (phase 0): loopback-only browser listener + UDS control app ---
    logos_mode: bool = False
    uds_path: str = ""
    control_token: str = ""
    allowed_hosts: str = ""
    disable_dotenv: bool = False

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

    # --- Backups (program paths only from environment, never the API) ---
    restic_path: str = "restic"
    rclone_path: str = "rclone"
    rclone_config: str = ""

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        file_secret_settings,
    ):
        """Drop the ``.env`` source entirely under Logos / KINDESK_DISABLE_DOTENV.

        Omitting the source (rather than pointing it at a missing file) guarantees a
        ``.env`` sitting in the CWD is never even opened.
        """
        init_kwargs = getattr(init_settings, "init_kwargs", None) or {}
        if _dotenv_suppressed(init_kwargs):
            return (init_settings, env_settings, file_secret_settings)
        return (init_settings, env_settings, dotenv_settings, file_secret_settings)

    @property
    def db_path(self) -> Path:
        return Path(self.data_dir) / "kindesk.db"

    @property
    def effective_host(self) -> str:
        """Bind address for the browser listener.

        Invariant 4: under Logos the browser listener binds ``127.0.0.1`` only, no
        matter what ``KINDESK_HOST`` says.
        """
        return "127.0.0.1" if self.logos_mode else self.host

    @property
    def effective_allowed_hosts(self) -> list[str]:
        """``Host`` header allow-list for ``TrustedHostMiddleware`` (empty = no filter)."""
        configured = [entry.strip() for entry in self.allowed_hosts.split(",") if entry.strip()]
        if configured:
            return ["*"] if "*" in configured else configured
        if self.logos_mode:
            return ["localhost", "127.0.0.1", "[::1]"]
        # KINDESK_HOST says nothing about the public name: a proxy in front of a
        # loopback install forwards its own. Self-hosters opt in instead.
        return []
