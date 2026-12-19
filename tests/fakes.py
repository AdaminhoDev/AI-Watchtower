"""Doublures de test : embeddings déterministes et LLM scripté (aucun réseau)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime

from veille.embeddings import DIMENSIONS, Vector, normalize
from veille.models import Article
from veille.normalize import canonical_url, url_hash
from veille.settings import Company, SourceType

_WORD = re.compile(r"[a-z0-9]+")
_STOP = {"the", "a", "an", "of", "to", "in", "for", "and", "on", "with", "its", "s"}


class FakeEmbedder:
    """Sac de mots haché sur 384 dimensions : des textes qui partagent leurs mots sont proches.

    Assez pour tester la logique de regroupement sans télécharger de modèle.
    """

    def __init__(self) -> None:
        self.calls = 0

    def embed(self, texts: Sequence[str]) -> list[Vector]:
        self.calls += 1
        vectors = []
        for text in texts:
            v = [0.0] * DIMENSIONS
            for word in _WORD.findall(text.lower()):
                if word not in _STOP:
                    h = int(hashlib.md5(word.encode()).hexdigest(), 16)
                    v[h % DIMENSIONS] += 1.0
            vectors.append(normalize(v))
        return vectors


Responder = Callable[[str, list[dict[str, str]]], str]


class FakeChat:
    """Client LLM scripté : chaque appel renvoie la réponse suivante (ou celle d'une fonction)."""

    def __init__(self, *responses: str | dict[str, object] | Responder) -> None:
        self._responses = list(responses)
        self.requests: list[tuple[str, list[dict[str, str]]]] = []

    async def chat(self, model: str, messages: list[dict[str, str]], *, json_mode: bool) -> str:
        self.requests.append((model, [dict(m) for m in messages]))
        if not self._responses:
            raise AssertionError("appel LLM inattendu")
        response = self._responses[0] if len(self._responses) == 1 else self._responses.pop(0)
        if callable(response):
            return response(model, messages)
        return response if isinstance(response, str) else json.dumps(response)


def triage_json(importance: int = 3, *, is_rumor: bool = False, **kw: object) -> dict[str, object]:
    return {
        "company": "nvidia",
        "category": "business",
        "news_type": "announcement",
        "importance": importance,
        "summary_fr": "Résumé de test.",
        "is_rumor": is_rumor,
        "reasoning": "test",
        **kw,
    }


def make_article(
    title: str,
    *,
    company: Company = "nvidia",
    source_type: SourceType = "press",
    source: str = "rss:test",
    url: str | None = None,
    content: str | None = None,
    published_at: datetime | None = None,
) -> Article:
    link = canonical_url(url or "https://example.com/" + re.sub(r"\W+", "-", title.lower()))
    return Article(
        url=link,
        url_hash=url_hash(link),
        title=title,
        content=content,
        published_at=published_at or datetime(2026, 12, 7, 12, tzinfo=UTC),
        source=source,
        source_type=source_type,
        companies=(company,),
    )
