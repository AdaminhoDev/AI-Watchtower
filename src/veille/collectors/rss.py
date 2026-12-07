"""Flux RSS / Atom : blogs et newsrooms officiels, historiques d'incidents des pages de statut."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

import feedparser

from veille.http import Http
from veille.models import RawItem
from veille.settings import RssFeedConfig


def entry_datetime(entry: Any) -> datetime | None:
    """Date d'un élément de flux, en UTC (feedparser la fournit déjà convertie en UTC)."""
    for key in ("published_parsed", "updated_parsed"):
        value = entry.get(key)
        if isinstance(value, time.struct_time):
            return datetime(*value[:6], tzinfo=UTC)
    return None


def entry_content(entry: Any) -> str | None:
    """Contenu complet si le flux le fournit, sinon le résumé."""
    contents = entry.get("content")
    if isinstance(contents, list) and contents:
        value = contents[0].get("value")
        if isinstance(value, str) and value.strip():
            return value
    summary = entry.get("summary")
    return summary if isinstance(summary, str) and summary.strip() else None


def parse_feed(body: bytes, cfg: RssFeedConfig, since: datetime) -> list[RawItem]:
    parsed = feedparser.parse(body)
    items: list[RawItem] = []
    for entry in parsed.entries:
        link = entry.get("link")
        title = entry.get("title")
        if not isinstance(link, str) or not isinstance(title, str) or not link:
            continue
        published = entry_datetime(entry)
        if published is not None and published < since:
            continue
        items.append(
            RawItem(
                source=f"rss:{cfg.name}",
                source_type=cfg.source_type,
                url=link,
                title=title,
                content=entry_content(entry),
                published_at=published,
                companies=(cfg.company,) if cfg.company else (),
            )
        )
    return items


class RssCollector:
    def __init__(self, cfg: RssFeedConfig, http: Http) -> None:
        self.name = f"rss:{cfg.name}"
        self._cfg = cfg
        self._http = http

    async def fetch(self, since: datetime) -> list[RawItem]:
        resp = await self._http.get(self._cfg.url, check_robots=True)
        return parse_feed(resp.content, self._cfg, since)
