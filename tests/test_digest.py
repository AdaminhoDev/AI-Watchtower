"""Résumés quotidien et hebdomadaire."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tests.fakes import FakeChat
from veille import digest, store
from veille.digest import (
    DigestEvent,
    DigestResult,
    Kind,
    dedup_key,
    due_key,
    render_by_company,
    run_digest,
    scheduled_digests,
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


def _paris(day: int, hour: int, minute: int = 0) -> datetime:
    """Décembre 2026, heure de Paris (UTC+1)."""
    return datetime(2026, 12, day, hour - 1, minute, tzinfo=UTC)


def test_due_keys_from_8am_daily_sunday_weekly_and_monday_catch_up() -> None:
    tz = "Europe/Paris"
    assert due_key("daily", _paris(9, 7, 59), tz, 8) is None
    assert due_key("daily", _paris(9, 8, 17), tz, 8) == "daily:2026-12-09"
    assert due_key("weekly", _paris(9, 8, 17), tz, 8) is None  # mercredi
    assert due_key("weekly", _paris(13, 7, 17), tz, 8) is None  # dimanche, trop tôt
    assert due_key("weekly", _paris(13, 8, 17), tz, 8) == "weekly:2026-W50"
    # Lundi : rattrapage de la semaine qui vient de finir, pas de la nouvelle.
    assert due_key("weekly", _paris(14, 9, 17), tz, 8) == "weekly:2026-W50"
    assert due_key("weekly", _paris(15, 9, 17), tz, 8) is None  # mardi : trop tard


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


# --- Envoi planifié (pendant `veille run`) ----------------------------------------------


def _event_at(conn: store.Conn, importance: int, summary: str, at: datetime) -> None:
    conn.execute(
        """
        INSERT INTO events (company, importance, summary_fr, title, triggered_by,
                            first_seen, last_seen, triaged_at)
        VALUES ('nvidia', %s, %s, 'titre', 'llm', %s, %s, %s)
        """,
        (importance, summary, at, at, at),
    )


async def _scheduled(
    conn: store.Conn, now: datetime
) -> tuple[Recorder, dict[str, dict[str, object]], list[str]]:
    recorder = Recorder()
    report, errors = await scheduled_digests(
        conn, Settings(llm_model_summary="summary-model"), [recorder], None, now=now
    )
    return recorder, report, errors


@pytest.mark.db
async def test_daily_window_runs_from_the_previous_daily(conn: store.Conn) -> None:
    # Le quotidien d'hier est parti tard (10 h 17) ; celui d'aujourd'hui part à 8 h 17.
    with conn.transaction():
        store.claim_notification(
            conn, kind="daily", event_id=None, dedup_key="daily:2026-12-08",
            sent_at=_paris(8, 10, 17),
        )  # fmt: skip
    _event_at(conn, 4, "Déjà dans le quotidien d'hier.", _paris(8, 9, 0))
    _event_at(conn, 4, "Trié après le quotidien d'hier.", _paris(8, 11, 0))
    _event_at(conn, 3, "Trié cette nuit.", _paris(9, 3, 0))

    recorder, report, errors = await _scheduled(conn, _paris(9, 8, 17))

    (msg,) = recorder.sent
    assert "Trié après le quotidien d'hier." in msg.body and "Trié cette nuit." in msg.body
    assert "Déjà dans" not in msg.body  # 23 h de fenêtre, et pourtant ni doublon ni trou
    assert report["daily"] == {
        "key": "daily:2026-12-09", "events": 2, "sent": True, "calm": False, "more": 0,
        "skipped": None,
    }  # fmt: skip
    assert report["weekly"] == {"skipped": "pas dû"} and errors == []


@pytest.mark.db
async def test_daily_window_is_capped_at_48h(conn: store.Conn) -> None:
    with conn.transaction():
        store.claim_notification(
            conn, kind="daily", event_id=None, dedup_key="daily:2026-12-05",
            sent_at=_paris(5, 8, 17),
        )  # fmt: skip
    _event_at(conn, 4, "Il y a trois jours.", _paris(6, 8, 0))
    _event_at(conn, 4, "Avant-hier soir.", _paris(7, 20, 0))
    recorder, _, _ = await _scheduled(conn, _paris(9, 8, 17))
    (msg,) = recorder.sent
    assert "Avant-hier soir." in msg.body and "Il y a trois jours." not in msg.body


@pytest.mark.db
async def test_empty_day_is_settled_at_the_first_run_after_8am(conn: store.Conn) -> None:
    _event_at(conn, 2, "Rien d'important.", _paris(9, 3, 0))
    recorder, report, _ = await _scheduled(conn, _paris(9, 8, 17))
    (calm,) = recorder.sent  # un court message, sans son, au lieu du silence
    assert calm.body == "Journée calme : rien d'important chez Nvidia, Anthropic et OpenAI."
    assert calm.priority == 2 and calm.title.startswith("Veille du ")
    assert report["daily"]["calm"] is True and report["daily"]["sent"] is True

    # Un événement arrive l'après-midi : pas de résumé à 15 h, il partira demain.
    _event_at(conn, 4, "Annonce de l'après-midi.", _paris(9, 14, 30))
    recorder, report, _ = await _scheduled(conn, _paris(9, 15, 17))
    assert recorder.sent == [] and report["daily"]["skipped"] == "déjà envoyé"
    recorder, _, _ = await _scheduled(conn, _paris(10, 8, 17))
    (msg,) = recorder.sent
    assert "Annonce de l'après-midi." in msg.body


@pytest.mark.db
async def test_weekly_on_sunday_then_nothing_on_monday(conn: store.Conn) -> None:
    _event_at(conn, 5, "Grosse annonce de la semaine.", _paris(10, 12, 0))
    recorder, report, _ = await _scheduled(conn, _paris(13, 8, 17))
    assert [m.priority for m in recorder.sent] == [2]  # quotidien « calme » (5 : pas au quotidien)
    assert report["weekly"] == {
        "key": "weekly:2026-W50", "sent": False, "skipped": "après le quotidien",
    }  # fmt: skip

    recorder, report, _ = await _scheduled(conn, _paris(13, 8, 47))  # exécution suivante
    assert [m.title for m in recorder.sent] == ["Veille de la semaine 50"]
    assert report["weekly"]["sent"] is True and report["daily"]["skipped"] == "déjà envoyé"

    recorder, report, _ = await _scheduled(conn, _paris(14, 8, 17))
    assert [m.priority for m in recorder.sent] == [2]  # seul le quotidien « calme » du lundi
    assert report["weekly"]["skipped"] == "déjà envoyé"


@pytest.mark.db
async def test_weekly_missed_on_sunday_is_caught_up_on_monday(conn: store.Conn) -> None:
    _event_at(conn, 5, "Grosse annonce de la semaine.", _paris(10, 12, 0))
    recorder, report, _ = await _scheduled(conn, _paris(14, 9, 17))  # aucune exécution dimanche
    assert report["weekly"]["skipped"] == "après le quotidien"  # le quotidien du lundi d'abord
    recorder, report, _ = await _scheduled(conn, _paris(14, 9, 47))
    assert [m.title for m in recorder.sent] == ["Veille de la semaine 50"]
    assert report["weekly"]["key"] == "weekly:2026-W50"


@pytest.mark.db
async def test_weekly_goes_in_the_same_run_if_the_daily_was_not_sent(conn: store.Conn) -> None:
    """Le report n'a lieu que si le quotidien vient de partir : un quotidien déjà envoyé plus
    tôt dans la journée, ou en échec, ne bloque pas l'hebdo."""
    with conn.transaction():
        store.claim_notification(
            conn, kind="daily", event_id=None, dedup_key="daily:2026-12-13",
            sent_at=_paris(13, 8, 17),
        )  # fmt: skip
    recorder, report, _ = await _scheduled(conn, _paris(13, 8, 47))
    assert report["daily"]["skipped"] == "déjà envoyé"
    assert [m.title for m in recorder.sent] == ["Veille de la semaine 50"]


@pytest.mark.db
async def test_a_failing_digest_is_reported_not_raised(
    conn: store.Conn, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*_args: object, **_kwargs: object) -> DigestResult:
        raise RuntimeError("panne")

    monkeypatch.setattr(digest, "run_digest", boom)
    _, report, errors = await _scheduled(conn, _paris(13, 8, 17))
    assert report["daily"]["skipped"] == "erreur" and report["weekly"]["skipped"] == "erreur"
    assert len(errors) == 2 and "panne" in errors[0]


@pytest.mark.db
async def test_calm_day_after_an_alert_says_nothing_else(conn: store.Conn) -> None:
    """« Rien d'important » serait faux si une alerte est partie pendant la période."""
    with conn.transaction():
        store.claim_notification(
            conn, kind="instant", event_id=None, dedup_key="instant:event:1",
            sent_at=_paris(9, 7, 32),
        )  # fmt: skip
    recorder, report, _ = await _scheduled(conn, _paris(9, 8, 17))
    (calm,) = recorder.sent
    assert calm.body == "Rien d'autre à signaler en dehors des alertes déjà envoyées."
    assert report["daily"]["calm"] is True


@pytest.mark.db
async def test_calm_week(conn: store.Conn) -> None:
    await _scheduled(conn, _paris(13, 8, 17))  # dimanche, rien du tout : quotidien calme
    recorder, report, _ = await _scheduled(conn, _paris(13, 8, 47))
    bodies = {m.title: m.body for m in recorder.sent}
    assert bodies["Veille de la semaine 50"] == (
        "Semaine calme : rien d'important chez Nvidia, Anthropic et OpenAI."
    )
    assert all(m.priority == 2 for m in recorder.sent)
    assert report["weekly"]["calm"] is True


@pytest.mark.db
async def test_calm_message_is_retried_if_no_channel_accepts(conn: store.Conn) -> None:
    class Down:
        name = "down"

        async def send(self, msg: Notification) -> None:
            raise RuntimeError("ntfy injoignable")

    report, _ = await scheduled_digests(conn, Settings(), [Down()], None, now=_paris(9, 8, 17))
    assert report["daily"]["sent"] is False
    recorder, report, _ = await _scheduled(conn, _paris(9, 8, 47))
    assert len(recorder.sent) == 1 and report["daily"]["calm"] is True


@pytest.mark.db
async def test_manual_digest_of_an_empty_day_sends_nothing(conn: store.Conn) -> None:
    recorder = Recorder()
    result = await run_digest("daily", conn, Settings(), [recorder], None, now=_paris(9, 8, 17))
    assert recorder.sent == [] and result.skipped == "aucun événement" and not result.calm


# --- Liens et « + N autres » ----------------------------------------------------------


def test_each_event_gets_its_raw_link_on_its_own_line() -> None:
    events = [
        DigestEvent(1, "openai", 4, "OpenAI baisse ses prix.", False, "https://openai.com/news/x"),
        DigestEvent(2, "openai", 3, "Sans lien.", False),
    ]
    assert render_by_company(events).splitlines() == [
        "OpenAI",
        "• [4] OpenAI baisse ses prix.",
        "https://openai.com/news/x",
        "• [3] Sans lien.",
    ]


def _event_id(
    conn: store.Conn,
    company: str,
    importance: int,
    summary: str,
    *,
    source_url: str | None = None,
    hours_ago: float = 2,
    triggered_by: str = "llm",
) -> int:
    seen = NOW - timedelta(hours=hours_ago)
    row = conn.execute(
        """
        INSERT INTO events (company, importance, summary_fr, title, triggered_by, source_url,
                            first_seen, last_seen)
        VALUES (%s, %s, %s, 'titre', %s, %s, %s, %s) RETURNING id
        """,
        (company, importance, summary, triggered_by, source_url, seen, seen),
    ).fetchone()
    assert row is not None
    return int(str(row[0]))


def _article(conn: store.Conn, event_id: int, url: str, source_type: str) -> None:
    conn.execute(
        """
        INSERT INTO articles (url, url_hash, title, source, source_type, published_at, event_id)
        VALUES (%s, md5(%s), 't', 'rss:test', %s, %s, %s)
        """,
        (url, url, source_type, NOW - timedelta(hours=3), event_id),
    )  # fmt: skip


@pytest.mark.db
async def test_link_is_the_most_official_article_without_tracking(conn: store.Conn) -> None:
    # La presse est arrivée d'abord (lien principal), le communiqué officiel ensuite.
    press = "https://www.cnbc.com/2026/12/07/openai-prices.html"
    launch = _event_id(conn, "openai", 4, "OpenAI baisse ses prix.", source_url=press)
    _article(conn, launch, press, "press")
    _article(conn, launch, "https://openai.com/index/new-prices?fbclid=abc&id=3", "official")
    # Événement de règle, sans article : son lien principal.
    _event_id(conn, "nvidia", 4, "NVDA +7,1 %.", source_url="https://finance.yahoo.com/quote/NVDA",
              triggered_by="rule:price")  # fmt: skip
    recorder, _ = await _digest(conn, "daily", None)
    (msg,) = recorder.sent
    lines = msg.body.splitlines()
    assert lines[lines.index("• [4] OpenAI baisse ses prix.") + 1] == (
        "https://openai.com/index/new-prices?id=3"
    )
    assert lines[lines.index("• [4] NVDA +7,1 %.") + 1] == "https://finance.yahoo.com/quote/NVDA"
    assert press not in msg.body  # un seul lien par événement


@pytest.mark.db
async def test_daily_shows_8_events_then_the_count_of_the_others(conn: store.Conn) -> None:
    for i in range(11):
        _event_id(conn, "nvidia", 3, f"Événement {i}.", hours_ago=2 + i / 10)
    recorder, result = await _digest(conn, "daily", None)
    (msg,) = recorder.sent
    assert msg.body.count("• [3]") == 8
    assert msg.body.endswith("\n\n+ 3 autres événements")
    assert (result.events, result.more) == (8, 3)


@pytest.mark.db
async def test_one_other_event_is_singular(conn: store.Conn) -> None:
    for i in range(9):
        _event_id(conn, "nvidia", 3, f"Événement {i}.")
    recorder, _ = await _digest(conn, "daily", None)
    assert recorder.sent[0].body.endswith("+ 1 autre événement")


@pytest.mark.db
async def test_digest_stays_under_the_ntfy_size_limit(conn: store.Conn) -> None:
    """Dix événements avec un long résumé et une longue adresse dépasseraient 4 096 octets :
    les moins importants passent dans « + N autres », le message reste un message."""
    for i in range(10):
        _event_id(conn, "anthropic", 5 - i % 2, "é" * 140 + f" {i}",
                  source_url=f"https://example.com/{'x' * 300}/{i}")  # fmt: skip
    recorder, result = await _digest(conn, "weekly", None)
    (msg,) = recorder.sent
    assert len(msg.body.encode("utf-8")) <= Settings().digest.max_message_bytes
    assert 1 <= result.events < 10 and result.more == 10 - result.events
    assert msg.body.endswith(f"+ {result.more} autres événements")
