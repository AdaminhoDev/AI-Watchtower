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
Company = Literal["nvidia", "anthropic", "openai"]
SourceType = Literal["official", "filing", "press", "community", "status", "release"]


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


# --- Collecte -------------------------------------------------------------------------


class CompanyConfig(_Section):
    """Mots-clés qui rattachent un article à une entreprise (insensible à la casse)."""

    keywords: list[str] = Field(default_factory=list)


class RssFeedConfig(_Section):
    name: str
    url: str
    source_type: SourceType = "official"
    company: Company | None = None  # entreprise d'office (flux officiel) ; sinon mots-clés


class HtmlPageConfig(_Section):
    """Page de news sans flux RSS : on en extrait les liens d'articles."""

    name: str
    url: str
    company: Company
    link_pattern: str  # regex sur le chemin de l'URL, ex. "^/news/[\\w-]+/?$"
    exclude_paths: list[str] = Field(default_factory=list)  # pages de rubrique, etc.
    min_title_words: int = Field(default=3, ge=1)
    source_type: SourceType = "official"


class GithubRepoConfig(_Section):
    repo: str = Field(pattern=r"^[\w.-]+/[\w.-]+$")  # "owner/name"
    company: Company
    tag_prefix: str = ""  # dépôt multi-paquets : ne garder que les tags de ce préfixe


class GithubConfig(_Section):
    repos: list[GithubRepoConfig] = Field(default_factory=list)


class EdgarNameWatch(_Section):
    """Entreprise sans ticker (ex. OpenAI) : on guette ses dépôts par nom."""

    name: str
    company: Company
    forms: list[str] = Field(default_factory=lambda: ["S-1"])


class EdgarConfig(_Section):
    tickers: dict[str, Company] = Field(default_factory=dict)  # {"NVDA": "nvidia"}
    forms: list[str] = Field(default_factory=list)
    name_watch: list[EdgarNameWatch] = Field(default_factory=list)


class TickerConfig(_Section):
    company: Company
    threshold_pct: float = Field(gt=0)


class PricesConfig(_Section):
    tickers: dict[str, TickerConfig] = Field(default_factory=dict)
    quote_url: str = "https://finance.yahoo.com/quote/{ticker}"  # lien joint à l'alerte


class CollectorsConfig(_Section):
    lookback_hours: int = Field(default=48, ge=1)  # on ignore ce qui est plus ancien
    timeout_s: float = Field(default=20.0, gt=0)
    max_content_chars: int = Field(default=4000, ge=100)
    rss: list[RssFeedConfig] = Field(default_factory=list)
    html: list[HtmlPageConfig] = Field(default_factory=list)
    github: GithubConfig = Field(default_factory=GithubConfig)
    edgar: EdgarConfig = Field(default_factory=EdgarConfig)
    prices: PricesConfig = Field(default_factory=PricesConfig)


# --- Règles et alertes ----------------------------------------------------------------


class RulesConfig(_Section):
    price_importance: int = Field(default=4, ge=1, le=5)  # variation au-delà du seuil du ticker
    price_critical_pct: float = Field(default=10.0, gt=0)  # au-delà : importance critique
    price_critical_importance: int = Field(default=5, ge=1, le=5)
    # Rattrapage : une variation de clôture ratée pendant la séance est signalée après coup,
    # tant que la clôture date de moins de N heures (96 h : couvre un week-end + un jour férié).
    price_catchup_max_hours: int = Field(default=96, ge=1)
    filing_importance: dict[str, int] = Field(default_factory=dict)  # {"8-K": 4, "S-1": 5}
    status_major_keywords: list[str] = Field(default_factory=list)
    status_major_importance: int = Field(default=5, ge=1, le=5)
    sdk_major_importance: int = Field(default=4, ge=1, le=5)


class AlertsConfig(_Section):
    rule_min_importance: int = Field(default=4, ge=1, le=5)  # alerte immédiate si règle ≥
    window_hours: int = Field(default=48, ge=1)  # on n'alerte pas sur un vieil événement


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,  # `NTFY_TOKEN=` vide dans .env = non défini
        extra="ignore",
    )

    # --- Secrets et variables d'environnement ---
    database_url: str = "postgresql://veille:veille@127.0.0.1:5433/veille"
    ntfy_server: str = "https://ntfy.sh"
    ntfy_topic: str | None = None
    ntfy_token: SecretStr | None = None
    http_user_agent: str = "ai-watchtower/0.1"
    finnhub_api_key: SecretStr | None = None
    github_token: SecretStr | None = None  # optionnel : relève la limite de l'API GitHub

    # --- Sections de config.toml ---
    notify: NotifyConfig = Field(default_factory=NotifyConfig)
    db: DbConfig = Field(default_factory=DbConfig)
    companies: dict[Company, CompanyConfig] = Field(default_factory=dict)
    collectors: CollectorsConfig = Field(default_factory=CollectorsConfig)
    rules: RulesConfig = Field(default_factory=RulesConfig)
    alerts: AlertsConfig = Field(default_factory=AlertsConfig)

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
