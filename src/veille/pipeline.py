"""Orchestration d'une exécution : collecte → normalisation → stockage → règles → alertes.

Le programme est sans état : tout ce qui doit survivre d'une exécution à l'autre est en base.
Un collecteur en échec est journalisé et compté, jamais fatal. Une alerte n'est marquée
« envoyée » que si au moins un canal l'a acceptée ; sinon elle repart à l'exécution suivante.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx

from veille import store
from veille.collectors.base import CollectorConfigError
from veille.collectors.edgar import EdgarCollector
from veille.collectors.github import GithubReleasesCollector
from veille.collectors.html_diff import HtmlDiffCollector
from veille.collectors.prices import PricesCollector
from veille.collectors.rss import RssCollector
from veille.http import Http
from veille.log import get_logger
from veille.models import Article, Collector, Quote, RawItem
from veille.normalize import Normalizer
from veille.notify import Notification, Notifier, alert_notification
from veille.rules import evaluate_article, price_rule
from veille.settings import Settings

log = get_logger("veille.pipeline")


@dataclass
class RunStats:
    items_by_collector: dict[str, int] = field(default_factory=dict)
    articles_kept: int = 0
    articles_new: int = 0
    quotes: int = 0
    rule_events: Counter[str] = field(default_factory=Counter)
    alerts_sent: int = 0
    alerts_failed: int = 0
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "items_by_collector": self.items_by_collector,
            "articles_kept": self.articles_kept,
            "articles_new": self.articles_new,
            "quotes": self.quotes,
            "rule_events": dict(self.rule_events),
            "alerts_sent": self.alerts_sent,
            "alerts_failed": self.alerts_failed,
            "errors": self.errors,
        }


@dataclass
class Collectors:
    items: list[Collector]
    prices: PricesCollector | None


def build_collectors(settings: Settings, http: Http, stats: RunStats) -> Collectors:
    """Construit les collecteurs activés. Un collecteur mal configuré est écarté (et compté)."""
    cfg = settings.collectors
    items: list[Collector] = [RssCollector(feed, http) for feed in cfg.rss]
    items += [HtmlDiffCollector(page, http) for page in cfg.html]
    token = settings.github_token.get_secret_value() if settings.github_token else None
    items += [GithubReleasesCollector(repo, http, token) for repo in cfg.github.repos]

    if cfg.edgar.tickers or cfg.edgar.name_watch:
        try:
            items.append(EdgarCollector(cfg.edgar, http))
        except CollectorConfigError as exc:
            log.error("collecteur désactivé", collector="edgar", error=str(exc))
            stats.errors.append(f"edgar: {exc}")

    prices: PricesCollector | None = None
    if cfg.prices.tickers:
        key = settings.finnhub_api_key.get_secret_value() if settings.finnhub_api_key else None
        try:
            prices = PricesCollector(cfg.prices, http, key)
        except CollectorConfigError as exc:
            log.error("collecteur désactivé", collector="prices", error=str(exc))
            stats.errors.append(f"prices: {exc}")
    return Collectors(items=items, prices=prices)


async def _safe_fetch(collector: Collector, since: datetime, stats: RunStats) -> list[RawItem]:
    try:
        items = await collector.fetch(since)
    except Exception as exc:  # un collecteur en échec ne fait jamais planter l'exécution
        log.error("échec du collecteur", collector=collector.name, error=repr(exc))
        stats.errors.append(f"{collector.name}: {exc!r}")
        return []
    stats.items_by_collector[collector.name] = len(items)
    return items


async def _safe_quotes(collector: PricesCollector | None, stats: RunStats) -> list[Quote]:
    if collector is None:
        return []
    try:
        return await collector.fetch_quotes()
    except Exception as exc:
        log.error("échec du collecteur", collector="prices", error=repr(exc))
        stats.errors.append(f"prices: {exc!r}")
        return []


def normalize_all(raw_items: list[RawItem], normalizer: Normalizer) -> list[Article]:
    """Normalise et dédoublonne le lot (un même lien peut venir de deux flux)."""
    by_hash: dict[str, Article] = {}
    for raw in raw_items:
        article = normalizer.normalize(raw)
        if article is not None and article.url_hash not in by_hash:
            by_hash[article.url_hash] = article
    return list(by_hash.values())


async def _send(notifiers: list[Notifier], msg: Notification) -> int:
    """Envoie sur tous les canaux. Renvoie le nombre de canaux qui ont accepté."""
    ok = 0
    for notifier in notifiers:
        try:
            await notifier.send(msg)
            ok += 1
        except Exception as exc:
            log.error("échec de l'envoi", channel=notifier.name, error=repr(exc))
    return ok


class _NotSent(Exception):
    """Aucun canal n'a accepté l'alerte : on annule sa réservation."""


async def send_alerts(
    conn: store.Conn,
    settings: Settings,
    notifiers: list[Notifier],
    *,
    now: datetime,
    dry_run: bool,
    stats: RunStats,
) -> None:
    since = now - timedelta(hours=settings.alerts.window_hours)
    pending = store.pending_rule_alerts(
        conn, min_importance=settings.alerts.rule_min_importance, since=since
    )
    for alert in pending:
        msg = alert_notification(alert)
        if dry_run:  # affichée, mais pas marquée comme envoyée
            await _send(notifiers, msg)
            continue
        try:
            with conn.transaction():
                if not store.claim_notification(
                    conn, kind="instant", event_id=alert.event_id, dedup_key=alert.dedup_key
                ):
                    continue  # une autre exécution l'a envoyée entre-temps
                if await _send(notifiers, msg) == 0:
                    raise _NotSent
        except _NotSent:
            stats.alerts_failed += 1
            continue
        stats.alerts_sent += 1
        log.info("alerte envoyée", event_id=alert.event_id, title=alert.title)


async def run_once(
    settings: Settings,
    conn: store.Conn,
    notifiers: list[Notifier],
    *,
    client: httpx.AsyncClient,
    now: datetime,
    dry_run: bool = False,
) -> RunStats:
    """Une exécution complète. `conn` doit être en autocommit (voir `store`)."""
    stats = RunStats()
    run_id = store.start_run(conn, now)
    since = now - timedelta(hours=settings.collectors.lookback_hours)

    http = Http(client, settings.http_user_agent)
    collectors = build_collectors(settings, http, stats)
    batches, quotes = await asyncio.gather(  # tous les collecteurs en parallèle
        asyncio.gather(*(_safe_fetch(c, since, stats) for c in collectors.items)),
        _safe_quotes(collectors.prices, stats),
    )

    # Normalisation et déduplication exacte par URL
    normalizer = Normalizer(settings.companies, settings.collectors.max_content_chars)
    raw_items = [item for batch in batches for item in batch]
    articles = normalize_all(raw_items, normalizer)
    stats.articles_kept = len(articles)
    upsert = store.upsert_articles(conn, articles) if articles else store.UpsertResult({}, 0)
    stats.articles_new = upsert.new

    # Règles sur les articles (réévaluées à chaque fois : la clé de règle évite les doublons)
    for article in articles:
        for hit in evaluate_article(article, settings.rules):
            if store.insert_rule_event(conn, hit, now=now, article_id=upsert.ids[article.url_hash]):
                stats.rule_events[hit.rule] += 1

    # Cours de bourse
    stats.quotes = len(quotes)
    for quote in quotes:
        store.insert_price_snapshot(conn, quote)
        price_hit = price_rule(
            quote,
            threshold_pct=settings.collectors.prices.tickers[quote.ticker].threshold_pct,
            now=now,
            quote_url=settings.collectors.prices.quote_url,
            cfg=settings.rules,
        )
        if price_hit is not None and store.insert_rule_event(conn, price_hit, now=now):
            stats.rule_events[price_hit.rule] += 1

    await send_alerts(conn, settings, notifiers, now=now, dry_run=dry_run, stats=stats)

    store.finish_run(conn, run_id, datetime.now(now.tzinfo), stats.as_dict())
    log.info("exécution terminée", run_id=run_id, dry_run=dry_run, **stats.as_dict())
    return stats
