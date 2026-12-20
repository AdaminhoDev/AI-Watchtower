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
from datetime import date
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


class HackerNewsQuery(_Section):
    query: str
    company: Company | None = None  # None : entreprise déduite des mots-clés


class HackerNewsConfig(_Section):
    """Recherche Hacker News (API Algolia) : histoires récentes avec assez de points."""

    queries: list[HackerNewsQuery] = Field(default_factory=list)
    min_points: int = Field(default=100, ge=0)


class CollectorsConfig(_Section):
    lookback_hours: int = Field(default=48, ge=1)  # on ignore ce qui est plus ancien
    timeout_s: float = Field(default=20.0, gt=0)
    max_content_chars: int = Field(default=4000, ge=100)
    rss: list[RssFeedConfig] = Field(default_factory=list)
    html: list[HtmlPageConfig] = Field(default_factory=list)
    github: GithubConfig = Field(default_factory=GithubConfig)
    edgar: EdgarConfig = Field(default_factory=EdgarConfig)
    prices: PricesConfig = Field(default_factory=PricesConfig)
    hn: HackerNewsConfig = Field(default_factory=HackerNewsConfig)


# --- Règles et alertes ----------------------------------------------------------------


class RulesConfig(_Section):
    price_importance: int = Field(default=4, ge=1, le=5)  # variation au-delà du seuil du ticker
    price_critical_pct: float = Field(default=10.0, gt=0)  # au-delà : importance critique
    price_critical_importance: int = Field(default=5, ge=1, le=5)
    # Alerte fondée sur le seul plus haut ou plus bas de séance (cours actuel sous le seuil) :
    # importance plafonnée, car un extrême peut venir d'une transaction isolée.
    price_extreme_max_importance: int = Field(default=4, ge=1, le=5)
    # Rattrapage : une variation de clôture ratée pendant la séance est signalée après coup,
    # tant que la clôture date de moins de N heures (96 h : couvre un week-end + un jour férié).
    price_catchup_max_hours: int = Field(default=96, ge=1)
    # Écart toléré entre la clôture précédente de Finnhub (`pc`) et celle qu'on a enregistrée
    # nous-mêmes : au-delà, c'est la nôtre qui sert de référence (voir rules.reference_close).
    price_prev_close_tolerance_pct: float = Field(default=1.0, gt=0)
    filing_importance: dict[str, int] = Field(default_factory=dict)  # {"8-K": 4, "S-1": 5}
    status_major_keywords: list[str] = Field(default_factory=list)
    status_major_importance: int = Field(default=5, ge=1, le=5)
    sdk_major_importance: int = Field(default=4, ge=1, le=5)


class AlertsConfig(_Section):
    rule_min_importance: int = Field(default=4, ge=1, le=5)  # alerte immédiate si règle ≥
    llm_min_importance: int = Field(default=5, ge=1, le=5)  # alerte immédiate si tri LLM ≥
    window_hours: int = Field(default=48, ge=1)  # on n'alerte pas sur un vieil événement
    max_links: int = Field(default=3, ge=1, le=3)


# --- Regroupement en événements, tri LLM, résumés --------------------------------------


def _grouped_source_types() -> list[SourceType]:
    return ["official", "press", "community", "status"]


def _official_source_types() -> list[SourceType]:
    return ["official", "filing"]


class DedupConfig(_Section):
    model: str = "BAAI/bge-small-en-v1.5"  # 384 dimensions, comme la colonne vector(384)
    cache_dir: str = ".fastembed_cache"
    threshold: float = Field(default=0.85, gt=0, le=1)  # similarité cosinus pour fusionner
    window_hours: int = Field(default=48, ge=1)  # on cherche parmi les événements récents
    embed_chars: int = Field(default=500, ge=50)  # titre + début du texte
    # Types de source regroupés en événements puis triés par le LLM. Les dépôts SEC et les
    # releases ne passent que par les règles : sinon chaque formulaire 4 coûterait un appel.
    source_types: list[SourceType] = Field(default_factory=_grouped_source_types)


class TriageConfig(_Section):
    rumor_single_source_cap: int = Field(default=3, ge=1, le=5)
    # Note maximale atteignable grâce aux bonus : un 5 ne vient que du LLM ou d'une règle.
    bonus_max_importance: int = Field(default=4, ge=1, le=5)
    # Plafonds par type de nouvelle, appliqués en dernier (après les bonus).
    follow_up_max_importance: int = Field(default=3, ge=1, le=5)
    analysis_max_importance: int = Field(default=2, ge=1, le=5)
    unrelated_max_importance: int = Field(default=1, ge=1, le=5)  # sans rapport réel
    # Fusion par clé d'événement : même entreprise, même clé, à moins de N heures d'écart.
    key_merge_hours: int = Field(default=48, ge=1)
    recent_keys_max: int = Field(default=30, ge=0)  # clés récentes montrées au LLM
    official_bonus_types: list[SourceType] = Field(default_factory=_official_source_types)
    many_sources_count: int = Field(default=5, ge=2)  # source_count ≥ N en 24 h : +1
    many_sources_hours: int = Field(default=24, ge=1)
    articles_per_event: int = Field(default=3, ge=1)  # articles montrés au LLM
    min_interval_s: float = Field(default=2.1, ge=0)  # ~28 appels/min : sous la limite de Groq
    timeout_s: float = Field(default=60.0, gt=0)


DEFAULT_TRACKING_PARAMS = (
    "utm_*", "fbclid", "gclid", "dclid", "msclkid", "yclid", "mc_cid", "mc_eid", "igshid",
    "_hsenc", "_hsmi", "mkt_tok", "ref", "ref_src", "cmpid", "ncid", "guccounter",
)  # fmt: skip


class DigestConfig(_Section):
    daily_min_importance: int = Field(default=3, ge=1, le=5)
    daily_max_importance: int = Field(default=4, ge=1, le=5)
    daily_max_items: int = Field(default=8, ge=1)  # au-delà : « + N autres événements »
    weekly_top: int = Field(default=10, ge=1)
    weekly_trends: int = Field(default=3, ge=1)
    # Envoi planifié (pendant `veille run`) : à partir de cette heure, heure de Paris.
    send_hour: int = Field(default=8, ge=0, le=23)
    # Fenêtre : depuis le résumé précédent du même type, au plus ceci.
    daily_max_window_hours: int = Field(default=48, ge=24)
    weekly_max_window_days: int = Field(default=8, ge=7)
    # Période vide : message « calme », en priorité ntfy basse (2 : ni son ni vibration).
    calm_priority: int = Field(default=2, ge=1, le=5)
    # Paramètres de suivi retirés des liens affichés (motifs, sans casse).
    tracking_params: list[str] = Field(default_factory=lambda: list(DEFAULT_TRACKING_PARAMS))
    # ntfy convertit en pièce jointe un message de plus de 4 096 octets (et APNs, pour
    # l'iPhone, plafonne vers 4 Ko) : au-delà, les derniers événements passent dans « + N ».
    max_message_bytes: int = Field(default=3800, ge=500, le=4096)


class AdminConfig(_Section):
    """Surveillance de l'agent : seuils au-delà desquels l'administrateur est prévenu."""

    min_runs_24h: int = Field(default=36, ge=1)  # ~75 % des 48 exécutions attendues
    max_consecutive_failed_runs: int = Field(default=3, ge=1)
    # Une exécution non terminée après ce délai est comptée en échec (le job dure 15 min au plus).
    unfinished_after_minutes: int = Field(default=20, ge=1)


class EvalConfig(_Section):
    """`veille eval` : notation à la main d'un échantillon d'événements triés."""

    # Début de la période évaluée (date de Paris) : le tri dans sa forme actuelle.
    since: date = date(2026, 12, 20)
    sample_size: int = Field(default=20, ge=1)  # échantillon aléatoire
    seed: int = 20261220  # tirage reproductible
    out_dir: str = "eval"  # résultats (Markdown) et notes (CSV), écrits par --report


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
    # Topic de l'administrateur : seulement les anomalies (facultatif, sans lui : pas de contrôle).
    ntfy_admin_topic: str | None = None
    http_user_agent: str = "ai-watchtower/0.1"
    finnhub_api_key: SecretStr | None = None
    github_token: SecretStr | None = None  # optionnel : relève la limite de l'API GitHub
    # LLM : n'importe quel endpoint compatible OpenAI (Groq, OpenRouter, Gemini, Ollama…)
    llm_base_url: str | None = None
    llm_api_key: SecretStr | None = None
    llm_model_triage: str | None = None
    llm_model_summary: str | None = None
    max_llm_calls_per_run: int = Field(default=30, ge=0)

    # --- Sections de config.toml ---
    notify: NotifyConfig = Field(default_factory=NotifyConfig)
    db: DbConfig = Field(default_factory=DbConfig)
    companies: dict[Company, CompanyConfig] = Field(default_factory=dict)
    collectors: CollectorsConfig = Field(default_factory=CollectorsConfig)
    rules: RulesConfig = Field(default_factory=RulesConfig)
    alerts: AlertsConfig = Field(default_factory=AlertsConfig)
    dedup: DedupConfig = Field(default_factory=DedupConfig)
    triage: TriageConfig = Field(default_factory=TriageConfig)
    digest: DigestConfig = Field(default_factory=DigestConfig)
    admin: AdminConfig = Field(default_factory=AdminConfig)
    eval: EvalConfig = Field(default_factory=EvalConfig)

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
