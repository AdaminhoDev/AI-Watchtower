"""Déduplication sémantique : regroupement des articles en événements.

1. La déduplication exacte (même URL canonique) est déjà faite par la base (`url_hash`).
2. Chaque nouvel article reçoit un embedding (titre + début du texte).
3. On cherche l'événement le plus proche de la même entreprise, vu dans la fenêtre récente
   (pgvector, distance cosinus). Au-dessus du seuil, l'article rejoint cet événement ;
   sinon il en crée un nouveau, qui sera trié par le LLM.

Un article déjà rattaché à un événement de règle (8-K, panne…) donne son vecteur à cet
événement : la presse qui en parle ensuite le rejoint au lieu de créer un doublon.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from veille.embeddings import Embedder, Vector, embedding_text, to_pg
from veille.models import Article
from veille.settings import DedupConfig
from veille.store import Conn

# Ordre de traitement d'un lot : la source la plus fiable crée l'événement (et lui donne
# son titre), les reprises viennent s'y rattacher.
SOURCE_PRIORITY = {
    "official": 0, "filing": 1, "status": 2, "release": 3, "press": 4, "community": 5,
}  # fmt: skip


@dataclass
class GroupingStats:
    embedded: int = 0
    attached: int = 0
    created: int = 0
    touched_events: set[int] = field(default_factory=set)  # source_count a changé


@dataclass(frozen=True)
class Match:
    event_id: int
    similarity: float


def nearest_event(conn: Conn, *, company: str, vector: Vector, since: datetime) -> Match | None:
    """Événement récent le plus proche. Ceux de l'amorçage comptent : ils servent de référence.

    Un événement fusionné dans un autre (`merged_into`) n'est plus candidat.
    """
    row = conn.execute(
        """
        SELECT id, 1 - (centroid <=> %(v)s::vector) AS similarity
        FROM events
        WHERE company = %(company)s AND last_seen >= %(since)s AND centroid IS NOT NULL
          AND merged_into IS NULL
        ORDER BY centroid <=> %(v)s::vector
        LIMIT 1
        """,
        {"v": to_pg(vector), "company": company, "since": since},
    ).fetchone()
    if row is None:
        return None
    return Match(event_id=int(str(row[0])), similarity=float(str(row[1])))


def refresh_event(conn: Conn, event_id: int, now: datetime) -> None:
    """Recalcule centroïde (moyenne des vecteurs) et nombre de sources de l'événement."""
    conn.execute(
        """
        UPDATE events e SET
          centroid = (SELECT avg(a.embedding) FROM articles a
                      WHERE a.event_id = e.id AND a.embedding IS NOT NULL),
          source_count = GREATEST(1, (SELECT count(*) FROM articles a WHERE a.event_id = e.id)),
          last_seen = GREATEST(e.last_seen, %s)
        WHERE e.id = %s
        """,
        (now, event_id),
    )


def _create_event(
    conn: Conn, article: Article, article_id: int, vector: Vector, now: datetime, bootstrap: bool
) -> int:
    row = conn.execute(
        """
        INSERT INTO events (company, title, source_url, centroid, source_count,
                            first_seen, last_seen, bootstrap)
        VALUES (%s, %s, %s, %s::vector, 1, %s, %s, %s)
        RETURNING id
        """,
        (article.companies[0], article.title, article.url, to_pg(vector), now, now, bootstrap),
    ).fetchone()
    assert row is not None
    event_id = int(str(row[0]))
    conn.execute("UPDATE articles SET event_id = %s WHERE id = %s", (event_id, article_id))
    return event_id


def group_articles(
    conn: Conn,
    articles: Sequence[Article],
    ids: dict[str, int],
    embedder: Embedder,
    cfg: DedupConfig,
    *,
    now: datetime,
    bootstrap: bool = False,
) -> GroupingStats:
    """Rattache à un événement les articles du lot qui n'ont pas encore d'embedding."""
    stats = GroupingStats()
    rows = conn.execute(
        "SELECT id, event_id FROM articles WHERE id = ANY(%s) AND embedding IS NULL",
        ([ids[a.url_hash] for a in articles],),
    ).fetchall()
    pending: dict[int, int | None] = {
        int(str(r[0])): (int(str(r[1])) if r[1] is not None else None) for r in rows
    }
    todo = sorted(
        (a for a in articles if ids[a.url_hash] in pending),
        key=lambda a: SOURCE_PRIORITY.get(a.source_type, 99),
    )
    vectors = embedder.embed([embedding_text(a, cfg.embed_chars) for a in todo])
    since = now - timedelta(hours=cfg.window_hours)

    for article, vector in zip(todo, vectors, strict=True):
        article_id = ids[article.url_hash]
        rule_event = pending[article_id]
        with conn.transaction():
            conn.execute(
                "UPDATE articles SET embedding = %s::vector WHERE id = %s",
                (to_pg(vector), article_id),
            )
            stats.embedded += 1
            if rule_event is not None:  # déjà rattaché par une règle
                refresh_event(conn, rule_event, now)
                continue
            if article.source_type not in cfg.source_types:
                continue  # dépôts SEC, releases : seulement les règles
            match = nearest_event(conn, company=article.companies[0], vector=vector, since=since)
            if match is not None and match.similarity >= cfg.threshold:
                conn.execute(
                    "UPDATE articles SET event_id = %s WHERE id = %s",
                    (match.event_id, article_id),
                )
                refresh_event(conn, match.event_id, now)
                stats.attached += 1
                stats.touched_events.add(match.event_id)
            else:
                _create_event(conn, article, article_id, vector, now, bootstrap)
                stats.created += 1
    return stats
