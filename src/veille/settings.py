"""Configuration de l'application.

Deux sources, avec des rôles distincts :
- les **variables d'environnement** (ou `.env` en local) : secrets et tout ce qui change
  entre le local et le cloud (`DATABASE_URL`, `NTFY_TOPIC`, clés d'API…) ;
- le fichier **config.toml** : seuils, listes, canaux… tout ce qui n'est pas secret.

Priorité (de la plus forte à la plus faible) : arguments explicites, env, `.env`, config.toml.
Le chemin du fichier TOML peut être changé avec la variable `VEILLE_CONFIG`.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

DEFAULT_CONFIG_PATH = "config.toml"

NotifierName = Literal["ntfy", "console"]


class _Section(BaseModel):
    """Base des sections de config.toml : une clé inconnue est une erreur (faute de frappe)."""

    model_config = ConfigDict(extra="forbid", frozen=True)


def _default_channels() -> list[NotifierName]:
    return ["ntfy"]


class NotifyConfig(_Section):
    channels: list[NotifierName] = Field(default_factory=_default_channels)
    timezone: str = "Europe/Paris"
    quiet_hours_start: int = Field(default=23, ge=0, le=23)
    quiet_hours_end: int = Field(default=7, ge=0, le=23)


class DbConfig(_Section):
    prune_content_after_days: int = Field(default=90, ge=1)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,  # `NTFY_TOKEN=` vide dans .env = non défini
        extra="ignore",
    )

    # --- Secrets et variables d'environnement ---
    database_url: str = "postgresql://veille:veille@localhost:5433/veille"
    ntfy_server: str = "https://ntfy.sh"
    ntfy_topic: str | None = None
    ntfy_token: SecretStr | None = None
    http_user_agent: str = "ai-watchtower/0.1"

    # --- Sections de config.toml ---
    notify: NotifyConfig = Field(default_factory=NotifyConfig)
    db: DbConfig = Field(default_factory=DbConfig)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        config_path = Path(os.environ.get("VEILLE_CONFIG", DEFAULT_CONFIG_PATH))
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            TomlConfigSettingsSource(settings_cls, toml_file=config_path),
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
