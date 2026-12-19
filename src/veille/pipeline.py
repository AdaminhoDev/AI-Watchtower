"""Orchestration d'une exécution.

collecte → normalisation → stockage (dédup exacte) → règles → regroupement en événements
(dédup sémantique) → tri LLM → alertes → résumés dus (quotidien, hebdo).

Le programme est sans état : tout ce qui doit survivre d'une exécution à l'autre est en base.
Un collecteur en échec est journalisé et compté, jamais fatal ; de même pour les embeddings
et le LLM, dont le travail est simplement repris à l'exécution suivante. Une alerte n'est
marquée « envoyée » que si au moins un canal l'a acceptée.

**Amorçage** : la première exécution sur une base vide (ou `--bootstrap`) enregistre et
regroupe tout ce qu'elle trouve, mais ne trie ni ne notifie rien : c'est l'état de référence.
Sans cela, la première exécution enverrait au LLM puis en alerte tout l'existant (par exemple
la vingtaine d'articles, sans date, de la page news d'Anthropic).
Seuls les cours y échappent : ils sont actuels par nature, leur alerte part à l'exécution
suivante.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

import httpx

from veille import store
from veille.collectors.base import CollectorConfigError
from veille.collectors.edgar import EdgarCollector
from veille.collectors.github import GithubReleasesCollector
from veille.collectors.hn import HackerNewsCollector
from veille.collectors.html_diff import HtmlDiffCollector
from veille.collectors.prices import PricesCollector
from veille.collectors.rss import RssCollector
from veille.dedup import group_articles
from veille.digest import scheduled_digests
from veille.embeddings import Embedder
from veille.health import RunSummary, check_health
from veille.http import Http
from veille.llm import LLM
from veille.log import get_logger
from veille.models import Article, Collector, Quote, RawItem
from veille.normalize import Normalizer
from veille.notify import Notifier, NotSentError, alert_notification, in_quiet_hours, send_all
from veille.rules import NEW_YORK, evaluate_article, price_rules, reference_close
from veille.settings import Settings
from veille.triage import readjust, triage_pending

log = get_logger("veille.pipeline")


@dataclass
class RunStats:
    bootstrap: bool = False
    dry_run: bool = False  # test : rien n'est envoyé ni marqué comme envoyé
    items_by_collector: dict[str, int] = field(default_factory=dict)
    articles_kept: int = 0
    articles_new: int = 0
    quotes: int = 0
    rule_events: Counter[str] = field(default_factory=Counter)
    embedded: int = 0
    events_created: int = 0
    articles_attached: int = 0
    importance_readjusted: int = 0
    llm_calls: int = 0
    triaged: int = 0
    triage_fallbacks: int = 0
    events_merged: int = 0  # fusionnés par clé d'événement
    admin_alerts: list[str] = field(default_factory=list)  # anomalies signalées
    untriaged_left: int = 0
    alerts_sent: int = 0
    alerts_failed: int = 0
    alerts_deferred: int = 0  # heures calmes : envoyées plus tard
    digests: dict[str, dict[str, object]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "bootstrap": self.bootstrap,
            "dry_run": self.dry_run,
            "items_by_collector": self.items_by_collector,
            "articles_kept": self.articles_kept,
            "articles_new": self.articles_new,
            "quotes": self.quotes,
            "rule_events": dict(self.rule_events),
            "embedded": self.embedded,
            "events_created": self.events_created,
            "articles_attached": self.articles_attached,
            "importance_readjusted": self.importance_readjusted,
            "llm_calls": self.llm_calls,
            "triaged": self.triaged,
            "triage_fallbacks": self.triage_fallbacks,
            "events_merged": self.events_merged,
            "admin_alerts": self.admin_alerts,
            "untriaged_left": self.untriaged_left,
            "alerts_sent": self.alerts_sent,
            "alerts_failed": self.alerts_failed,
            "alerts_deferred": self.alerts_deferred,
            "digests": self.digests,
            "errors": self.errors,
        }

    def error(self, where: str, exc: BaseException | str) -> None:
        text = exc if isinstance(exc, str) else repr(exc)
        self.errors.append(f"{where}: {text}")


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
    if cfg.hn.queries:
        items.append(HackerNewsCollector(cfg.hn, http))

    if cfg.edgar.tickers or cfg.edgar.name_watch:
        try:
            items.append(EdgarCollector(cfg.edgar, http))
        except CollectorConfigError as exc:
            log.error("collecteur désactivé", collector="edgar", error=str(exc))
            stats.error("edgar", str(exc))

    prices: PricesCollector | None = None
    if cfg.prices.tickers:
        key = settings.finnhub_api_key.get_secret_value() if settings.finnhub_api_key else None
        try:
            prices = PricesCollector(cfg.prices, http, key)
        except CollectorConfigError as exc:
            log.error("collecteur désactivé", collector="prices", error=str(exc))
            stats.error("prices", str(exc))
    return Collectors(items=items, prices=prices)


async def _safe_fetch(collector: Collector, since: datetime, stats: RunStats) -> list[RawItem]:
    try:
        items = await collector.fetch(since)
    except Exception as exc:  # un collecteur en échec ne fait jamais planter l'exécution
        log.error("échec du collecteur", collector=collector.name, error=repr(exc))
        stats.error(collector.name, exc)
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
        stats.error("prices", exc)
        return []


def normalize_all(raw_items: list[RawItem], normalizer: Normalizer) -> list[Article]:
    """Normalise et dédoublonne le lot (un même lien peut venir de deux flux)."""
    by_hash: dict[str, Article] = {}
    for raw in raw_items:
        article = normalizer.normalize(raw)
        if article is not None and article.url_hash not in by_hash:
            by_hash[article.url_hash] = article
    return list(by_hash.values())


async def send_alerts(
    conn: store.Conn,
    settings: Settings,
    notifiers: list[Notifier],
    *,
    now: datetime,
    dry_run: bool,
    stats: RunStats,
) -> None:
    pending = store.pending_alerts(
        conn,
        rule_min_importance=settings.alerts.rule_min_importance,
        llm_min_importance=settings.alerts.llm_min_importance,
        since=now - timedelta(hours=settings.alerts.window_hours),
    )
    quiet = in_quiet_hours(now, settings.notify)
    for alert in pending:
        if not alert.links:  # jamais d'alerte sans lien source vérifiable
            log.warning("alerte sans lien source ignorée", event_id=alert.event_id)
            continue
        if quiet and alert.importance < 5:
            stats.alerts_deferred += 1  # reste en attente : partira après les heures calmes
            continue
        msg = alert_notification(alert)
        if dry_run:  # affichée, mais pas marquée comme envoyée
            await send_all(notifiers, msg)
            continue
        try:
            with conn.transaction():
                if not store.claim_notification(
                    conn, kind="instant", event_id=alert.event_id, dedup_key=alert.dedup_key
                ):
                    continue  # une autre exécution l'a envoyée entre-temps
                if await send_all(notifiers, msg) == 0:
                    raise NotSentError
        except NotSentError:
            stats.alerts_failed += 1
            continue
        stats.alerts_sent += 1
        log.info("alerte envoyée", event_id=alert.event_id, title=alert.title)


async def _triage(
    conn: store.Conn, settings: Settings, llm: LLM | None, now: datetime, stats: RunStats
) -> None:
    if llm is None or not settings.llm_model_triage:
        log.warning("tri LLM désactivé : LLM_* non configuré")
        stats.error("triage", "LLM non configuré (LLM_BASE_URL, LLM_API_KEY, LLM_MODEL_TRIAGE)")
        return
    result = await triage_pending(
        conn,
        llm,
        model=settings.llm_model_triage,
        cfg=settings.triage,
        budget=settings.max_llm_calls_per_run,
        content_chars=settings.collectors.max_content_chars,
        now=now,
    )
    stats.triaged = result.triaged
    stats.triage_fallbacks = result.fallbacks
    stats.events_merged = result.merged
    stats.untriaged_left = result.remaining
    if result.failed:
        stats.error("triage", "appel LLM en échec, repris à la prochaine exécution")


async def run_once(
    settings: Settings,
    conn: store.Conn,
    notifiers: list[Notifier],
    *,
    client: httpx.AsyncClient,
    embedder: Embedder | None,
    llm: LLM | None,
    now: datetime,
    dry_run: bool = False,
    bootstrap: bool | None = None,
    digests: bool = True,
    admin: Notifier | None = None,
) -> RunStats:
    """Une exécution complète. `conn` doit être en autocommit (voir `store`).

    `bootstrap=None` : amorçage automatique si aucune exécution précédente n'a abouti.
    `digests=False` : pas de résumé planifié (tests des alertes seules).
    `admin` : canal de l'administrateur ; s'il est donné, contrôle des anomalies à la fin.
    """
    stats = RunStats(dry_run=dry_run)
    run_id = store.start_run(conn, now)
    if bootstrap is None:
        bootstrap = not store.has_finished_run(conn, before_run_id=run_id)
    stats.bootstrap = bootstrap
    if bootstrap:
        log.info("exécution d'amorçage : rien ne sera trié ni notifié")
    since = now - timedelta(hours=settings.collectors.lookback_hours)

    # 1. Collecte, tous les collecteurs en parallèle
    http = Http(client, settings.http_user_agent)
    collectors = build_collectors(settings, http, stats)
    batches, quotes = await asyncio.gather(
        asyncio.gather(*(_safe_fetch(c, since, stats) for c in collectors.items)),
        _safe_quotes(collectors.prices, stats),
    )

    # 2. Normalisation et déduplication exacte par URL
    normalizer = Normalizer(settings.companies, settings.collectors.max_content_chars)
    articles = normalize_all([item for batch in batches for item in batch], normalizer)
    stats.articles_kept = len(articles)
    upsert = store.upsert_articles(conn, articles) if articles else store.UpsertResult({}, 0)
    stats.articles_new = upsert.new

    # 3. Règles (réévaluées à chaque fois : la clé de règle évite les doublons)
    for article in articles:
        for hit in evaluate_article(article, settings.rules):
            article_id = upsert.ids[article.url_hash]
            if store.insert_rule_event(
                conn, hit, now=now, article_id=article_id, bootstrap=bootstrap
            ):
                stats.rule_events[hit.rule] += 1
    stats.quotes = len(quotes)
    for quote in quotes:
        store.insert_price_snapshot(conn, quote)
        # Notre propre clôture de la séance précédente, pour contrôler le `pc` de Finnhub.
        day_start = datetime.combine(quote.ts.astimezone(NEW_YORK).date(), time(), NEW_YORK)
        recorded = store.last_snapshot_before(conn, quote.ticker, day_start)
        reference = reference_close(
            quote, recorded, tolerance_pct=settings.rules.price_prev_close_tolerance_pct
        )
        if reference != quote.prev_close:
            log.warning(
                "clôture précédente de Finnhub incohérente : on garde la nôtre",
                ticker=quote.ticker,
                finnhub_prev_close=quote.prev_close,
                recorded_close=reference,
            )
        price_hits = price_rules(
            quote,
            threshold_pct=settings.collectors.prices.tickers[quote.ticker].threshold_pct,
            now=now,
            quote_url=settings.collectors.prices.quote_url,
            cfg=settings.rules,
            prev_close=reference,
        )
        # Jamais marqué « amorçage » : un cours est toujours actuel, ce n'est pas un historique
        # à taire. L'alerte part à l'exécution suivante.
        for price_hit in price_hits:
            if store.insert_rule_event(conn, price_hit, now=now):
                stats.rule_events[price_hit.rule] += 1

    # 4. Regroupement en événements (embeddings + pgvector)
    touched: set[int] = set()
    if embedder is not None and articles:
        try:
            grouping = group_articles(
                conn, articles, upsert.ids, embedder, settings.dedup, now=now, bootstrap=bootstrap
            )
            stats.embedded = grouping.embedded
            stats.events_created = grouping.created
            stats.articles_attached = grouping.attached
            touched = grouping.touched_events
        except Exception as exc:  # modèle indisponible… : les articles seront repris
            log.error("échec du regroupement en événements", error=repr(exc))
            stats.error("dedup", exc)

    # 5. Tri LLM des nouveaux événements, puis alertes (sauf pendant l'amorçage)
    failure: Exception | None = None
    if not bootstrap:
        try:
            stats.importance_readjusted = readjust(conn, touched, settings.triage)
            await _triage(conn, settings, llm, now, stats)
            await send_alerts(conn, settings, notifiers, now=now, dry_run=dry_run, stats=stats)
        except Exception as exc:  # les résumés partent quand même ; l'erreur est relancée à la fin
            log.error("échec du tri ou des alertes", error=repr(exc))
            stats.error("alerts", exc)
            failure = exc

    # 6. Résumés dus (quotidien à partir de 8 h, hebdo le dimanche) : ni en dry-run ni pendant
    # l'amorçage. Un échec est noté sans faire échouer l'exécution.
    if digests and not bootstrap and not dry_run:
        stats.digests, digest_errors = await scheduled_digests(
            conn, settings, notifiers, llm, now=now
        )
        stats.errors += digest_errors
    stats.llm_calls = llm.calls if llm is not None else 0

    # 7. Surveillance : trop peu d'exécutions, échecs répétés (jamais en dry-run).
    if admin is not None and not dry_run:
        try:
            stats.admin_alerts = await check_health(
                conn,
                admin,
                current=RunSummary(started_at=now, finished=True, errors=tuple(stats.errors)),
                current_run_id=run_id,
                now=now,
                cfg=settings.admin,
                timezone=settings.notify.timezone,
            )
        except Exception as exc:
            log.error("échec du contrôle des anomalies", error=repr(exc))
            stats.error("health", exc)

    store.finish_run(conn, run_id, datetime.now(now.tzinfo), stats.as_dict())
    log.info("exécution terminée", run_id=run_id, **stats.as_dict())
    if failure is not None:
        raise failure
    return stats
