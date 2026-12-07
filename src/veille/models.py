"""Modèles de données qui circulent dans le pipeline.

`RawItem` : ce que renvoie un collecteur, tel quel (le contenu peut encore être du HTML).
`Article` : un `RawItem` normalisé (URL canonique, texte brut, entreprises détectées).
`Quote` : un cours de bourse, traité à part par la règle de variation de cours.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from veille.settings import Company, SourceType


class RawItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: str  # nom du collecteur, ex. "rss:openai-news"
    source_type: SourceType
    url: str
    title: str
    content: str | None = None  # peut contenir du HTML
    published_at: AwareDatetime | None = None
    companies: tuple[Company, ...] = ()  # connues d'office (flux officiel, ticker…)
    meta: dict[str, str] = Field(default_factory=dict)  # données utiles aux règles


class Article(BaseModel):
    model_config = ConfigDict(frozen=True)

    url: str  # canonique
    url_hash: str
    title: str
    content: str | None
    published_at: AwareDatetime | None
    source: str
    source_type: SourceType
    companies: tuple[Company, ...]
    meta: dict[str, str] = Field(default_factory=dict)


class Quote(BaseModel):
    model_config = ConfigDict(frozen=True)

    ticker: str
    company: Company
    price: float
    prev_close: float
    ts: AwareDatetime  # heure de la dernière transaction
    high: float | None = None  # plus haut de la séance du cours
    low: float | None = None  # plus bas de la séance du cours


class Collector(Protocol):
    name: str

    async def fetch(self, since: datetime) -> list[RawItem]: ...
