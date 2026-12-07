"""Résumés quotidien et hebdomadaire."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tests.fakes import FakeChat
from veille import store
from veille.digest import (
    DigestEvent,
    DigestResult,
    Kind,
    dedup_key,
    render_by_company,
    run_digest,
)
from veille.llm import LLM
from veille.notify import Notification
from veille.settings import Settings

# Lundi 7 décembre 2026, 20 h à Paris (heure du quotidien).
NOW = datetime(2026, 12, 7, 19, 0, tzinfo=UTC)


class Recorder:
    name = "recorder"

    def __init__(self) -> None:
        self.sent: list[Notification] = []

    async def send(self, msg: Notification) -> None:
        self.sent.append(msg)


def test_dedup_keys_use_local_date_and_iso_week() -> None:
    late = datetime(2026, 12, 6, 23, 30, tzinfo=UTC)  # déjà lundi 7 à Paris
    assert dedup_key("daily", late, "Europe/Paris") == "daily:2026-12-07"
    assert dedup_key("weekly", late, "Europe/Paris") == "weekly:2026-W50"
    assert dedup_key("weekly", late, "UTC") == "weekly:2026-W49"


def test_render_groups_by_company_and_truncates() -> None:
    events = [
        DigestEvent(1, "openai", 4, "OpenAI baisse ses prix.", False),
        DigestEvent(2, "nvidia", 4, "x" * 200, False),
        DigestEvent(3, "openai", 3, "Rachat évoqué.", True),
    ]
    text = render_by_company(events)
    openai_block, nvidia_block = text.split("\n\n")
    assert openai_block.splitlines() == [
        "OpenAI",
        "• [4] OpenAI baisse ses prix.",
        "• [3] Rachat évoqué. (rumeur)",
    ]
    line = nvidia_block.splitlines()[1]
    assert line.endswith("…") and len(line) == len("• [4] ") + 140


# --- Avec la base -----------------------------------------------------------------------


def _event(
    conn: store.Conn,
    company: str,
    importance: int,
    summary: str,
    *,
    hours_ago: float = 2,
    bootstrap: bool = False,
) -> None:
    seen = NOW - timedelta(hours=hours_ago)
    conn.execute(
        """
        INSERT INTO events (company, importance, summary_fr, title, triggered_by,
                            first_seen, last_seen, bootstrap)
        VALUES (%s, %s, %s, 'titre', 'llm', %s, %s, %s)
        """,
        (company, importance, summary, seen, seen, bootstrap),
    )


def _fill(conn: store.Conn) -> None:
    _event(conn, "nvidia", 4, "Nvidia signe un gros contrat.")
    _event(conn, "openai", 3, "OpenAI ouvre un bureau à Paris.")
    _event(conn, "anthropic", 5, "Anthropic lance un modèle.")  # déjà alerté : pas au quotidien
    _event(conn, "nvidia", 2, "Analyse sans nouveauté.")  # trop peu important
    _event(conn, "openai", 4, "Vieille nouvelle.", hours_ago=30)  # hors des 24 h
    _event(conn, "nvidia", 4, "Amorçage.", bootstrap=True)


async def _digest(
    conn: store.Conn, kind: Kind, chat: FakeChat | None, *, dry_run: bool = False
) -> tuple[Recorder, DigestResult]:
    settings = Settings(llm_model_summary="summary-model")
    recorder = Recorder()
    llm = LLM(chat) if chat else None
    result = await run_digest(
        kind,
        conn,
        settings,
        [recorder],
        llm,
        now=NOW,
        dry_run=dry_run,
    )
    return recorder, result


@pytest.mark.db
async def test_daily_lists_importance_3_and_4_of_the_last_24h(conn: store.Conn) -> None:
    _fill(conn)
    chat = FakeChat({"intro_fr": "Journée chargée pour Nvidia."})
    recorder, result = await _digest(conn, "daily", chat)

    (msg,) = recorder.sent
    assert msg.title == "Veille du lundi 7 décembre"
    assert msg.body == (
        "Journée chargée pour Nvidia.\n\n"
        "Nvidia\n• [4] Nvidia signe un gros contrat.\n\n"
        "OpenAI\n• [3] OpenAI ouvre un bureau à Paris."
    )
    assert result.sent is True
    model, messages = chat.requests[0]
    assert model == "summary-model"
    assert "<evenements>" in messages[1]["content"]
    assert "Amorçage" not in messages[1]["content"]


@pytest.mark.db
async def test_daily_is_sent_once_per_day(conn: store.Conn) -> None:
    _fill(conn)
    await _digest(conn, "daily", None)
    recorder, result = await _digest(conn, "daily", None)
    assert recorder.sent == [] and result.skipped == "déjà envoyé"


@pytest.mark.db
async def test_daily_dry_run_does_not_claim_the_day(conn: store.Conn) -> None:
    _fill(conn)
    dry, _ = await _digest(conn, "daily", None, dry_run=True)
    real, _ = await _digest(conn, "daily", None)
    assert len(dry.sent) == 1 and len(real.sent) == 1


@pytest.mark.db
async def test_daily_without_valid_llm_answer_still_goes_out(conn: store.Conn) -> None:
    _fill(conn)
    recorder, _ = await _digest(conn, "daily", FakeChat("pas du json", "{}"))
    (msg,) = recorder.sent
    assert msg.body.startswith("Nvidia\n")  # pas d'introduction


@pytest.mark.db
async def test_daily_with_nothing_to_say_sends_nothing(conn: store.Conn) -> None:
    _event(conn, "nvidia", 2, "Rien.")
    recorder, result = await _digest(conn, "daily", FakeChat())
    assert recorder.sent == [] and result.skipped == "aucun événement"


@pytest.mark.db
async def test_weekly_top_events_and_trends(conn: store.Conn) -> None:
    _fill(conn)
    chat = FakeChat({"trends_fr": ["Nvidia multiplie les contrats.", "OpenAI s'étend.", "x", "y"]})
    recorder, _ = await _digest(conn, "weekly", chat)
    (msg,) = recorder.sent
    assert msg.title == "Veille de la semaine 50"
    lines = msg.body.splitlines()
    assert lines[:5] == [
        "Les plus importants :",
        "• [5] Anthropic lance un modèle.",
        "• [4] Nvidia signe un gros contrat.",
        "• [4] Vieille nouvelle.",
        "• [3] OpenAI ouvre un bureau à Paris.",
    ]
    assert lines[-4:] == [
        "Tendances :",
        "→ Nvidia multiplie les contrats.",
        "→ OpenAI s'étend.",
        "→ x",
    ]
