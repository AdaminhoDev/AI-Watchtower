"""Déduplication sémantique : regroupement des articles en événements."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.fakes import FakeEmbedder, make_article
from veille import store
from veille.dedup import GroupingStats, group_articles
from veille.embeddings import FastEmbedder, cache_key, cosine
from veille.models import Article
from veille.rules import RuleHit
from veille.settings import DedupConfig

NOW = datetime(2026, 12, 7, 16, 20, tzinfo=UTC)
CFG = DedupConfig()
MODEL_CACHE = Path(__file__).resolve().parents[1] / ".fastembed_cache"


def _group(
    conn: store.Conn, *articles: Article, now: datetime = NOW, bootstrap: bool = False
) -> GroupingStats:
    ids = store.upsert_articles(conn, articles).ids
    return group_articles(conn, articles, ids, FakeEmbedder(), CFG, now=now, bootstrap=bootstrap)


def _events(conn: store.Conn) -> list[tuple[str, str, int, bool]]:
    rows = conn.execute(
        "SELECT company, title, source_count, bootstrap FROM events ORDER BY id"
    ).fetchall()
    return [(str(r[0]), str(r[1]), int(str(r[2])), bool(r[3])) for r in rows]


@pytest.mark.db
async def test_same_story_from_two_sources_is_one_event(conn: store.Conn) -> None:
    title = "Nvidia reports record quarterly revenue"
    stats = _group(
        conn,
        make_article(title, url="https://press.example/a"),
        make_article(title + " again", url="https://other.example/b"),
        make_article("Anthropic opens an office in Tokyo", company="anthropic"),
    )
    assert (stats.embedded, stats.created, stats.attached) == (3, 2, 1)
    assert sorted(_events(conn)) == [
        ("anthropic", "Anthropic opens an office in Tokyo", 1, False),
        ("nvidia", title, 2, False),
    ]
    assert len(stats.touched_events) == 1


@pytest.mark.db
async def test_official_source_creates_the_event_and_names_it(conn: store.Conn) -> None:
    press = make_article("OpenAI launches GPT-6 model", company="openai", url="https://p.ex/1")
    official = make_article(
        "OpenAI launches GPT-6 model", company="openai", source_type="official", url="https://o/1"
    )
    _group(conn, press, official)  # la presse arrive en premier dans le lot
    row = conn.execute("SELECT source_url FROM events").fetchone()
    assert row is not None and row[0] == "https://o/1"


@pytest.mark.db
async def test_never_merges_across_companies(conn: store.Conn) -> None:
    _group(
        conn,
        make_article("Big chip deal announced", url="https://a.ex/1"),
        make_article("Big chip deal announced", company="openai", url="https://b.ex/2"),
    )
    assert len(_events(conn)) == 2


@pytest.mark.db
async def test_old_event_outside_window_is_not_reused(conn: store.Conn) -> None:
    title = "Nvidia stock rises after earnings"
    _group(conn, make_article(title, url="https://a.ex/1"), now=NOW - timedelta(hours=72))
    stats = _group(conn, make_article(title, url="https://b.ex/2"))
    assert stats.created == 1 and stats.attached == 0
    assert len(_events(conn)) == 2


@pytest.mark.db
async def test_grouping_is_idempotent(conn: store.Conn) -> None:
    article = make_article("Nvidia unveils a new GPU")
    _group(conn, article)
    again = _group(conn, article)  # même article revu à l'exécution suivante
    assert again.embedded == 0 and again.created == 0
    assert len(_events(conn)) == 1


@pytest.mark.db
async def test_filings_and_releases_only_go_through_rules(conn: store.Conn) -> None:
    stats = _group(
        conn,
        make_article("Form 4 - NVIDIA CORP", source_type="filing"),
        make_article("openai-python v2.4.1", company="openai", source_type="release"),
    )
    assert stats.embedded == 2 and stats.created == 0
    assert _events(conn) == []


@pytest.mark.db
async def test_press_joins_the_rule_event_it_talks_about(conn: store.Conn) -> None:
    filing = make_article("Nvidia files 8-K on CFO departure", source_type="filing")
    ids = store.upsert_articles(conn, [filing]).ids
    hit = RuleHit(
        rule="filing",
        key="filing:x",
        company="nvidia",
        category="people",
        importance=4,
        title="Dépôt SEC 8-K",
        summary_fr="…",
        url=filing.url,
    )
    event_id = store.insert_rule_event(conn, hit, now=NOW, article_id=ids[filing.url_hash])
    _group(conn, filing)  # l'article du dépôt donne son vecteur à l'événement de règle

    stats = _group(conn, make_article("Nvidia files 8-K on CFO departure, report says"))
    assert stats.created == 0 and stats.touched_events == {event_id}
    row = conn.execute("SELECT source_count FROM events WHERE id = %s", (event_id,)).fetchone()
    assert row is not None and row[0] == 2


@pytest.mark.db
async def test_bootstrap_events_are_flagged(conn: store.Conn) -> None:
    _group(conn, make_article("Nvidia old story"), bootstrap=True)
    assert _events(conn) == [("nvidia", "Nvidia old story", 1, True)]


# --- Vrai modèle (s'il est déjà téléchargé : jamais de réseau dans les tests) -------------


@pytest.mark.skipif(not MODEL_CACHE.exists(), reason="modèle d'embeddings non téléchargé")
def test_real_model_separates_rephrasings_from_other_stories(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    embedder = FastEmbedder(CFG.model, str(MODEL_CACHE))
    same = [
        (
            "Nvidia reports record quarterly revenue of $57 billion",
            "Nvidia posts record $57 billion revenue in third quarter",
        ),
        (
            "OpenAI releases GPT-6, its most capable model yet",
            "OpenAI launches GPT-6 model",
        ),
    ]
    different = [
        (
            "Nvidia reports record quarterly revenue of $57 billion",
            "Nvidia unveils Rubin GPU at its developer conference",
        ),
        (
            "OpenAI releases GPT-6, its most capable model yet",
            "OpenAI appoints a new chief financial officer",
        ),
    ]
    vectors = embedder.embed([t for pair in same + different for t in pair])
    sims = [cosine(vectors[i], vectors[i + 1]) for i in range(0, len(vectors), 2)]
    same_sims, different_sims = sims[: len(same)], sims[len(same) :]
    assert min(same_sims) > max(different_sims)


def test_cache_key_ne_depend_que_du_modele_et_de_fastembed() -> None:
    model = "BAAI/bge-small-en-v1.5"
    assert cache_key(model, "0.9.1") == "fastembed-BAAI-bge-small-en-v1.5-0.9.1"
    assert cache_key(model, "0.9.2") != cache_key(model, "0.9.1")
