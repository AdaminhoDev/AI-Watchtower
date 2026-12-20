"""`veille eval` : échantillons, séance de notation et résultats."""

from __future__ import annotations

import csv
import io
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from veille import evaluate, store
from veille.evaluate import EvalEvent, Ratings

TZ = "Europe/Paris"
NOW = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)
SINCE = date(2026, 12, 20)


def _ev(
    eid: int,
    importance: int = 3,
    *,
    company: str = "nvidia",
    llm_company: str | None = "nvidia",
    adjustments: tuple[str, ...] = (),
) -> EvalEvent:
    return EvalEvent(
        id=eid, company=company, title=f"Titre {eid}", summary=f"Résumé {eid}.",
        triaged_at=datetime(2026, 12, 21, 9, 0, tzinfo=UTC), importance=importance,
        llm_importance=importance, news_type="announcement", adjustments=adjustments,
        llm_company=llm_company, links=(f"https://example.com/{eid}",),
    )  # fmt: skip


# --- Fonctions pures ---------------------------------------------------------------------


def test_draw_is_reproducible_and_only_tops_up_the_sample() -> None:
    population = list(range(1, 51))
    first = evaluate.draw_random(population, set(), 20, seed=7)
    assert len(first) == 20 and first == evaluate.draw_random(population, set(), 20, seed=7)
    # Séance suivante, avec de nouveaux événements : le tirage passé ne bouge pas.
    assert evaluate.draw_random([*population, 51, 52], set(first), 20, seed=7) == []
    # Un tiré sorti de la période ne compte plus : on complète d'un seul.
    topped = evaluate.draw_random(population[1:], set(first) | {1}, 20, seed=7)
    assert len(topped) == (1 if 1 in first else 0) and not set(topped) & set(first)


def test_draw_takes_everything_when_the_period_is_small() -> None:
    assert evaluate.draw_random([3, 1, 2], set(), 20, seed=7) == [1, 2, 3]


def test_queue_holds_random_and_capped_events_not_yet_rated() -> None:
    events = [
        _ev(1), _ev(2, adjustments=("type_cap:3",)), _ev(3), _ev(4, adjustments=("type_cap:2",)),
    ]  # fmt: skip
    ratings = Ratings(notes={4: 2}, in_random={1, 2})
    assert sorted(evaluate.queue(events, ratings, seed=7)) == [1, 2]  # 3 : hors échantillons


def test_the_rater_never_sees_the_llm_verdict() -> None:
    event = _ev(9, 5, llm_company="openai", adjustments=("official:+1", "type_cap:3"))
    text = evaluate.format_event(event, 2, 7, TZ)
    assert "Résumé (LLM) : Résumé 9." in text and "https://example.com/9" in text
    assert "Nvidia · trié le 21/12/2026" in text and "2/7" in text
    for hidden in ("5", "type_cap", "official", "announcement", "OpenAI", "openai"):
        assert hidden not in text.replace("n° 9", "").replace("2026", "")


def test_rate_saves_each_note_at_once_and_stops_on_q() -> None:
    events = [_ev(1), _ev(2), _ev(3)]
    answers = iter(["4", "x", "s", "q"])  # 1 → 4 ; 2 : réponse invalide puis passé ; 3 : quitte
    saved: list[tuple[int, int]] = []
    shown: list[str] = []
    notes = evaluate.rate(
        events, [1, 2, 3], ask=lambda _: next(answers), show=shown.append,
        save=lambda e, r: saved.append((e, r)), timezone=TZ,
    )  # fmt: skip
    assert notes == {1: 4} and saved == [(1, 4)]
    assert any("Réponse attendue" in line for line in shown)


def test_compare_counts_agreement_false_alerts_and_misses() -> None:
    members = [_ev(1, 5), _ev(2, 5), _ev(3, 2), _ev(4, 1), _ev(5, 3), _ev(6, 4)]
    notes = {1: 5, 2: 3, 3: 4, 4: 1, 5: 1}  # 6 : pas encore noté
    r = evaluate.compare("x", members, notes)
    assert (r.members, r.rated, r.within_one, r.exact) == (6, 5, 2, 2)
    assert (r.llm_fives, r.false_alerts) == (2, (2,))
    assert (r.llm_low, r.misses) == (2, (3,))


def test_company_disagreements_ignore_multiple_and_unknown() -> None:
    events = [
        _ev(1, company="anthropic", llm_company="openai"),
        _ev(2, company="nvidia", llm_company="multiple"),
        _ev(3, company="openai", llm_company=None),  # trié avant la migration 008
        _ev(4),
    ]
    r = evaluate.company_disagreements(events)
    assert (r.period_events, r.known, r.disagreements) == (4, 3, ((1, "anthropic", "openai"),))


def test_markdown_states_every_base_and_the_summary_limit() -> None:
    events = [_ev(1, 5), _ev(2, 2, adjustments=("type_cap:3",)), _ev(3, company="anthropic",
              llm_company="openai")]  # fmt: skip
    ratings = Ratings(notes={1: 3, 2: 4}, in_random={1, 3})
    md = evaluate.render_markdown(evaluate.build_report(events, ratings, since=SINCE, now=NOW), TZ)
    assert "Résultats du 23/12/2026 à 11 h 00" in md and "depuis le 20/12/2026" in md
    assert "Événements notés : **1** sur 2 de l'échantillon" in md
    assert "Fausses alertes (LLM à 5, moi à 3 ou moins) : **1** sur 1 événements" in md
    assert "(n° 1)" in md
    assert "Ratés (LLM à 2 ou moins, moi à 4 ou plus) : **1** sur 1 événements" in md
    assert "**1** désaccords sur 3 événements dont l'entreprise" in md
    assert "n° 3 : Anthropic pour le code, OpenAI pour le LLM" in md
    assert "Le résumé du LLM était affiché pendant la notation" in md


def test_csv_has_one_row_per_rated_event() -> None:
    events = [_ev(1, 4, adjustments=("type_cap:3",)), _ev(2)]
    text = evaluate.render_csv(events, Ratings(notes={1: 5}, in_random={1, 2}), TZ)
    rows = list(csv.DictReader(io.StringIO(text)))
    assert len(rows) == 1
    assert rows[0]["ma_note"] == "5" and rows[0]["note_finale"] == "4"
    assert rows[0]["plafonne"] == "oui" and rows[0]["echantillon_aleatoire"] == "oui"
    assert rows[0]["trie_le"] == "2026-12-21 10:00"


# --- Avec la base ------------------------------------------------------------------------


def _insert(
    conn: store.Conn,
    importance: int,
    triaged_at: datetime,
    *,
    triggered_by: str = "llm",
    adjustments: list[str] | None = None,
    merged_into: int | None = None,
    bootstrap: bool = False,
) -> int:
    row = conn.execute(
        """
        INSERT INTO events (company, importance, llm_importance, summary_fr, title, triggered_by,
                            importance_adjustments, merged_into, bootstrap, llm_company,
                            first_seen, last_seen, triaged_at)
        VALUES ('nvidia', %s, %s, 'Résumé.', 'Titre', %s, %s, %s, %s, 'nvidia', %s, %s, %s)
        RETURNING id
        """,
        (importance, importance, triggered_by, adjustments or [], merged_into, bootstrap,
         triaged_at, triaged_at, triaged_at),
    ).fetchone()  # fmt: skip
    assert row is not None
    return int(str(row[0]))


IN_PERIOD = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)


@pytest.fixture
def period(conn: store.Conn) -> Iterator[dict[str, int]]:
    ids = {
        "kept": _insert(conn, 4, IN_PERIOD),
        "capped": _insert(conn, 3, IN_PERIOD, adjustments=["type_cap:3"]),
        "before": _insert(conn, 4, datetime(2026, 12, 19, 22, 59, tzinfo=UTC)),  # 23 h 59 Paris
        "rule": _insert(conn, 4, IN_PERIOD, triggered_by="rule:sec_8k"),
        "bootstrap": _insert(conn, 4, IN_PERIOD, bootstrap=True),
    }
    ids["merged"] = _insert(conn, 4, IN_PERIOD, merged_into=ids["kept"])
    yield ids


@pytest.mark.db
def test_only_llm_events_of_the_period_are_evaluated(
    conn: store.Conn, period: dict[str, int]
) -> None:
    events = evaluate.load_events(conn, evaluate.period_start(SINCE, TZ))
    assert [e.id for e in events] == [period["kept"], period["capped"]]
    assert events[1].capped and not events[0].capped


def _session(
    conn: store.Conn, answers: list[str], *, save: bool = True
) -> tuple[list[EvalEvent], Ratings, list[str]]:
    it = iter(answers)
    shown: list[str] = []
    events, ratings = evaluate.session(
        conn, since=SINCE, sample_size=2, seed=3, timezone=TZ, now=NOW,
        ask=lambda _: next(it), show=shown.append, save=save,
    )  # fmt: skip
    return events, ratings, shown


@pytest.mark.db
def test_session_saves_draw_and_notes_and_resumes(conn: store.Conn, period: dict[str, int]) -> None:
    _, ratings, _ = _session(conn, ["5", "q"])  # une note, puis on quitte
    assert len(ratings.in_random) == 2 and len(ratings.notes) == 1
    stored = evaluate.load_ratings(conn)
    assert stored.in_random == ratings.in_random and stored.notes == ratings.notes

    _, ratings, shown = _session(conn, ["2"])  # reprise : il ne reste qu'un événement
    assert "1 à noter" in shown[0] and len(ratings.notes) == 2
    assert evaluate.load_ratings(conn).in_random == stored.in_random  # même tirage


@pytest.mark.db
def test_no_save_writes_nothing(conn: store.Conn, period: dict[str, int]) -> None:
    _, ratings, shown = _session(conn, ["3", "3"], save=False)
    assert len(ratings.notes) == 2 and "rien ne sera enregistré" in shown[0]
    assert conn.execute("SELECT count(*) FROM eval_ratings").fetchone() == (0,)


@pytest.mark.db
def test_report_writes_markdown_and_csv(
    conn: store.Conn, period: dict[str, int], tmp_path: Path
) -> None:
    _session(conn, ["4", "4"])
    result, events, ratings = evaluate.report(conn, since=SINCE, timezone=TZ, now=NOW)
    md, notes = evaluate.write_outputs(tmp_path / "eval", result, events, ratings, TZ)
    assert "# Évaluation du tri LLM" in md.read_text(encoding="utf-8")
    assert len(notes.read_text(encoding="utf-8").splitlines()) == 3  # en-tête + 2 notes
    assert b"\r\n" not in md.read_bytes()
