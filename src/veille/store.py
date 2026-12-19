"""Lecture et écriture de l'état du pipeline dans Postgres (SQL explicite, pas d'ORM).

La connexion doit être en autocommit : chaque bloc `conn.transaction()` est alors une vraie
transaction, validée à sa sortie (et non un simple point de sauvegarde d'une transaction
implicite restée ouverte).

Toutes les écritures sont idempotentes : relancer une exécution ne crée ni article en double
(`articles.url_hash` unique), ni événement de règle en double (`events.rule_key` unique), ni
notification en double (`notifications.dedup_key` unique).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

import psycopg
from psycopg.types.json import Jsonb

from veille.models import Article, Quote
from veille.rules import RecordedClose, RuleHit

Conn = psycopg.Connection[tuple[object, ...]]


@dataclass(frozen=True)
class UpsertResult:
    ids: dict[str, int]  # url_hash → id, pour tous les articles du lot
    new: int  # combien n'étaient pas encore en base


def upsert_articles(conn: Conn, articles: Sequence[Article]) -> UpsertResult:
    """Insère les nouveaux articles ; met à jour titre et texte de ceux qui ont changé.

    La mise à jour compte pour les pages de statut : un incident garde son URL mais son texte
    évolue (« dégradé » puis « panne totale »), et les règles le réévaluent.
    """
    new = 0
    with conn.transaction():
        for a in articles:
            row = conn.execute(
                """
                INSERT INTO articles (url, url_hash, title, content, source, source_type,
                                      published_at, companies)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (url_hash) DO UPDATE
                  SET title = EXCLUDED.title,
                      content = COALESCE(EXCLUDED.content, articles.content)
                  WHERE (articles.title, articles.content)
                        IS DISTINCT FROM (EXCLUDED.title, EXCLUDED.content)
                RETURNING (xmax = 0) AS inserted
                """,
                (
                    a.url,
                    a.url_hash,
                    a.title,
                    a.content,
                    a.source,
                    a.source_type,
                    a.published_at,
                    list(a.companies),
                ),
            ).fetchone()
            if row is not None and row[0]:
                new += 1
        rows = conn.execute(
            "SELECT url_hash, id FROM articles WHERE url_hash = ANY(%s)",
            ([a.url_hash for a in articles],),
        ).fetchall()
    return UpsertResult(ids={str(h): int(str(i)) for h, i in rows}, new=new)


def insert_rule_event(
    conn: Conn,
    hit: RuleHit,
    *,
    now: datetime,
    article_id: int | None = None,
    bootstrap: bool = False,
) -> int | None:
    """Crée l'événement d'une règle. Renvoie son id, ou None s'il existait déjà."""
    with conn.transaction():
        row = conn.execute(
            """
            INSERT INTO events (company, category, importance, title, summary_fr, triggered_by,
                                rule_key, source_url, first_seen, last_seen, triaged_at,
                                bootstrap)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (rule_key) DO NOTHING
            RETURNING id
            """,
            (
                hit.company,
                hit.category,
                hit.importance,
                hit.title,
                hit.summary_fr,
                f"rule:{hit.rule}",
                hit.key,
                hit.url,
                now,
                now,
                now,
                bootstrap,
            ),
        ).fetchone()
        if row is None:
            return None
        event_id = int(str(row[0]))
        if article_id is not None:
            conn.execute(
                "UPDATE articles SET event_id = %s WHERE id = %s AND event_id IS NULL",
                (event_id, article_id),
            )
    return event_id


def insert_price_snapshot(conn: Conn, quote: Quote) -> None:
    with conn.transaction():
        conn.execute(
            """
            INSERT INTO price_snapshots (ticker, ts, price, prev_close)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (ticker, ts) DO NOTHING
            """,
            (quote.ticker, quote.ts, quote.price, quote.prev_close),
        )


def last_snapshot_before(conn: Conn, ticker: str, before: datetime) -> RecordedClose | None:
    """Dernier cours enregistré avant `before` (à `reference_close` de vérifier que c'est
    bien la clôture de la séance précédente)."""
    row = conn.execute(
        """
        SELECT ts, price FROM price_snapshots
        WHERE ticker = %s AND ts < %s
        ORDER BY ts DESC LIMIT 1
        """,
        (ticker, before),
    ).fetchone()
    if row is None:
        return None
    ts, price = row
    assert isinstance(ts, datetime)
    return RecordedClose(ts=ts, price=float(str(price)))


@dataclass(frozen=True)
class PendingAlert:
    event_id: int
    company: str
    category: str
    importance: int
    title: str
    summary_fr: str
    links: list[str]
    is_rumor: bool = False
    from_llm: bool = False

    @property
    def dedup_key(self) -> str:
        return f"instant:event:{self.event_id}"


def pending_alerts(
    conn: Conn, *, rule_min_importance: int, llm_min_importance: int, since: datetime
) -> list[PendingAlert]:
    """Événements assez importants, récents, hors amorçage, non fusionnés, pas encore notifiés.

    Seuils distincts : une règle est fiable dès l'importance 4, le LLM seulement à 5.
    Liens : le lien principal, puis les autres sources, les plus officielles d'abord.
    """
    rows = conn.execute(
        """
        SELECT e.id, e.company, e.category, e.importance, e.title, e.summary_fr,
               array_remove(
                 ARRAY[e.source_url]
                 || ARRAY(SELECT a.url FROM articles a
                          WHERE a.event_id = e.id AND a.url IS DISTINCT FROM e.source_url
                          ORDER BY CASE a.source_type WHEN 'official' THEN 0 WHEN 'filing' THEN 1
                                     WHEN 'status' THEN 2 WHEN 'press' THEN 3 ELSE 4 END,
                                   a.published_at NULLS LAST
                          LIMIT 2),
                 NULL),
               e.is_rumor, e.triggered_by = 'llm'
        FROM events e
        WHERE NOT e.bootstrap AND e.merged_into IS NULL
          AND ((e.triggered_by LIKE 'rule:%%' AND e.importance >= %s)
               OR (e.triggered_by = 'llm' AND e.importance >= %s))
          AND e.first_seen >= %s
          AND NOT EXISTS (
            SELECT 1 FROM notifications n WHERE n.dedup_key = 'instant:event:' || e.id
          )
        ORDER BY e.importance DESC, e.first_seen
        """,
        (rule_min_importance, llm_min_importance, since),
    ).fetchall()
    return [
        PendingAlert(
            event_id=int(str(r[0])),
            company=str(r[1]),
            category=str(r[2] or "other"),
            importance=int(str(r[3])),
            title=str(r[4] or ""),
            summary_fr=str(r[5] or ""),
            links=[str(u) for u in r[6]] if isinstance(r[6], list) else [],
            is_rumor=bool(r[7]),
            from_llm=bool(r[8]),
        )
        for r in rows
    ]


def has_finished_run(conn: Conn, *, before_run_id: int) -> bool:
    """Une exécution précédente s'est-elle terminée ? Sinon, c'est la première : amorçage."""
    row = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM runs WHERE id < %s AND finished_at IS NOT NULL)",
        (before_run_id,),
    ).fetchone()
    return bool(row and row[0])


def claim_notification(
    conn: Conn,
    *,
    kind: str,
    event_id: int | None,
    dedup_key: str,
    sent_at: datetime | None = None,
) -> bool:
    """Réserve l'envoi (à appeler dans une transaction). False s'il a déjà eu lieu.

    Si deux exécutions tournent en même temps, la seconde attend la fin de la transaction de
    la première sur la contrainte d'unicité, puis voit le conflit : un seul envoi.
    """
    row = conn.execute(
        """
        INSERT INTO notifications (kind, event_id, dedup_key, sent_at)
        VALUES (%s, %s, %s, COALESCE(%s, now()))
        ON CONFLICT (dedup_key) DO NOTHING
        RETURNING id
        """,
        (kind, event_id, dedup_key, sent_at),
    ).fetchone()
    return row is not None


def start_run(conn: Conn, started_at: datetime) -> int:
    with conn.transaction():
        row = conn.execute(
            "INSERT INTO runs (started_at) VALUES (%s) RETURNING id", (started_at,)
        ).fetchone()
    assert row is not None
    return int(str(row[0]))


def finish_run(conn: Conn, run_id: int, finished_at: datetime, stats: dict[str, object]) -> None:
    with conn.transaction():
        conn.execute(
            "UPDATE runs SET finished_at = %s, stats = %s WHERE id = %s",
            (finished_at, Jsonb(stats), run_id),
        )
