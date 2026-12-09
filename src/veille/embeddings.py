"""Embeddings de texte, calculés en local avec fastembed (CPU, gratuit).

Le modèle (`BAAI/bge-small-en-v1.5`, 384 dimensions) est téléchargé au premier usage dans
`cache_dir`, puis réutilisé. En CI, ce dossier est mis en cache entre deux exécutions.
Les vecteurs sont normalisés : la similarité cosinus est alors un simple produit scalaire.
"""

from __future__ import annotations

import math
import re
import sys
from collections.abc import Sequence
from typing import Any, Protocol

from veille.models import Article

Vector = list[float]
DIMENSIONS = 384


class Embedder(Protocol):
    def embed(self, texts: Sequence[str]) -> list[Vector]: ...


class FastEmbedder:
    """Charge le modèle à la première utilisation (quelques secondes, ~130 Mo la 1re fois)."""

    def __init__(self, model: str, cache_dir: str) -> None:
        self._model_name = model
        self._cache_dir = cache_dir
        self._model: Any = None

    def embed(self, texts: Sequence[str]) -> list[Vector]:
        if not texts:
            return []
        if self._model is None:
            from fastembed import TextEmbedding  # import lent : seulement si on en a besoin

            self._model = TextEmbedding(model_name=self._model_name, cache_dir=self._cache_dir)
        return [normalize([float(x) for x in v]) for v in self._model.embed(list(texts))]


def cache_key(model: str, fastembed_version: str) -> str:
    """Clé du cache CI du modèle : ne change qu'avec le modèle ou la version de fastembed.

    Changer autre chose dans `config.toml` ne doit pas relancer le téléchargement (~130 Mo).
    """
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", model)
    return f"fastembed-{slug}-{fastembed_version}"


def normalize(vector: Vector) -> Vector:
    norm = math.sqrt(sum(x * x for x in vector))
    return vector if norm == 0 else [x / norm for x in vector]


def cosine(a: Vector, b: Vector) -> float:
    return sum(x * y for x, y in zip(normalize(a), normalize(b), strict=True))


def to_pg(vector: Vector) -> str:
    """Littéral pgvector ('[0.1,0.2,…]'), à caster en `::vector` dans la requête."""
    return "[" + ",".join(f"{x:.7g}" for x in vector) + "]"


def embedding_text(article: Article, max_chars: int) -> str:
    """Titre + début du texte : assez pour reconnaître un sujet, sans diluer le titre."""
    text = article.title
    if article.content:
        text += ". " + article.content
    return text[:max_chars]


if __name__ == "__main__":
    # `python -m veille.embeddings` : télécharge le modèle (CI).
    # `python -m veille.embeddings --cache-key` : affiche la clé du cache CI.
    from importlib.metadata import version

    from veille.settings import get_settings

    cfg = get_settings().dedup
    if "--cache-key" in sys.argv[1:]:
        print(cache_key(cfg.model, version("fastembed")))
    else:
        FastEmbedder(cfg.model, cfg.cache_dir).embed(["warm-up"])
        print(f"modèle {cfg.model} prêt dans {cfg.cache_dir}")
