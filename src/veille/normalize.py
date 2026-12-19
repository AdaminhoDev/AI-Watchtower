"""Normalisation : `RawItem` → `Article`.

- URL canonique (sans `utm_*` ni fragment) et son empreinte, clé de la déduplication exacte ;
- contenu ramené à du texte brut et tronqué ;
- entreprises concernées : celles connues d'office par la source, plus celles détectées
  par mots-clés. Un article qui ne concerne aucune entreprise est ignoré.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from fnmatch import fnmatchcase
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from selectolax.lexbor import LexborHTMLParser

from veille.models import Article, RawItem
from veille.settings import Company, CompanyConfig

_DEFAULT_PORTS = {"http": 80, "https": 443}
_WHITESPACE = re.compile(r"\s+")
_SLASHES = re.compile(r"/{2,}")


def canonical_url(url: str) -> str:
    """Forme stable d'une URL : deux liens vers la même page donnent la même chaîne."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if parts.port and parts.port != _DEFAULT_PORTS.get(scheme):
        host = f"{host}:{parts.port}"
    path = _SLASHES.sub("/", parts.path) or "/"
    if len(path) > 1:
        path = path.rstrip("/")
    query = urlencode(
        [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _is_tracking(k)]
    )
    return urlunsplit((scheme, host, path, query, ""))


def _is_tracking(param: str) -> bool:
    return param.lower().startswith("utm_")


def display_url(url: str, tracking_params: Sequence[str]) -> str:
    """Adresse à afficher dans une notification : sans paramètres de suivi ni ancre.

    `tracking_params` : motifs de noms de paramètres (`utm_*`, `fbclid`…), sans casse.
    Distinct de `canonical_url`, qui sert au calcul de `url_hash` : élargir celle-ci
    changerait l'empreinte d'articles déjà en base, qui reviendraient comme nouveaux.
    """
    parts = urlsplit(url.strip())
    patterns = [p.lower() for p in tracking_params]
    query = urlencode(
        [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if not any(fnmatchcase(k.lower(), pattern) for pattern in patterns)
        ]
    )
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def url_hash(canonical: str) -> str:
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def html_to_text(content: str) -> str:
    """Texte brut d'un fragment HTML (ou d'un texte déjà brut), espaces normalisés."""
    if "<" in content:
        tree = LexborHTMLParser(content)
        for node in tree.css("script, style"):
            node.decompose()
        content = tree.text(separator=" ")
    return _WHITESPACE.sub(" ", content).strip()


def truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars].rsplit(" ", 1)[0]
    return cut + "…"


def _keyword_pattern(keywords: list[str]) -> re.Pattern[str] | None:
    words = [re.escape(k.strip()) for k in keywords if k.strip()]
    if not words:
        return None
    return re.compile(r"\b(?:" + "|".join(words) + r")\b", re.IGNORECASE)


class Normalizer:
    def __init__(self, companies: Mapping[Company, CompanyConfig], max_content_chars: int) -> None:
        self._patterns = {
            company: pattern
            for company, cfg in companies.items()
            if (pattern := _keyword_pattern(cfg.keywords)) is not None
        }
        self._max_content_chars = max_content_chars

    def detect_companies(self, text: str) -> list[Company]:
        return [company for company, pattern in self._patterns.items() if pattern.search(text)]

    def normalize(self, raw: RawItem) -> Article | None:
        """Renvoie None si l'élément n'a pas de titre ou ne concerne aucune entreprise."""
        title = html_to_text(raw.title)
        if not title:
            return None
        content = html_to_text(raw.content) if raw.content else ""
        companies = list(
            dict.fromkeys([*raw.companies, *self.detect_companies(f"{title} {content}")])
        )
        if not companies:
            return None
        url = canonical_url(raw.url)
        return Article(
            url=url,
            url_hash=url_hash(url),
            title=title,
            content=truncate(content, self._max_content_chars) or None,
            published_at=raw.published_at,
            source=raw.source,
            source_type=raw.source_type,
            companies=tuple(companies),
            meta=raw.meta,
        )
