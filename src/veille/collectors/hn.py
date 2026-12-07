"""Hacker News, via l'API de recherche Algolia : histoires récentes ayant assez de points.

Le seuil de points sert de filtre de bruit : une histoire qui n'intéresse personne sur HN
n'est pas un signal. Le lien retenu est celui de l'article d'origine (meilleur pour la
déduplication avec la presse), ou la page de discussion HN s'il n'y en a pas.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from veille.http import Http
from veille.models import RawItem
from veille.settings import HackerNewsConfig, HackerNewsQuery

SEARCH_URL = "https://hn.algolia.com/api/v1/search_by_date"
ITEM_URL = "https://news.ycombinator.com/item?id={id}"


def parse_hits(data: Any, query: HackerNewsQuery, min_points: int) -> list[RawItem]:
    items: list[RawItem] = []
    for hit in data.get("hits", []):
        title = hit.get("title")
        points = hit.get("points") or 0
        if not title or points < min_points:
            continue
        discussion = ITEM_URL.format(id=hit["objectID"])
        items.append(
            RawItem(
                source="hn",
                source_type="community",
                url=hit.get("url") or discussion,
                title=title,
                published_at=datetime.fromtimestamp(int(hit["created_at_i"]), tz=UTC),
                companies=(query.company,) if query.company else (),
                meta={"points": str(points), "discussion": discussion},
            )
        )
    return items


class HackerNewsCollector:
    name = "hn"

    def __init__(self, cfg: HackerNewsConfig, http: Http) -> None:
        self._cfg = cfg
        self._http = http

    async def fetch(self, since: datetime) -> list[RawItem]:
        items: list[RawItem] = []
        for query in self._cfg.queries:
            resp = await self._http.get(
                SEARCH_URL,
                params={
                    "query": query.query,
                    "tags": "story",
                    "numericFilters": (
                        f"points>={self._cfg.min_points},created_at_i>{int(since.timestamp())}"
                    ),
                    "hitsPerPage": 50,
                },
            )
            items += parse_hits(resp.json(), query, self._cfg.min_points)
        return items
