"""Évaluation du tri LLM : `veille eval`.

L'utilisateur note lui-même des événements triés par le LLM, sans voir la note du tri, puis
le programme compare. Deux échantillons, aux résultats calculés séparément :

- **aléatoire** : `sample_size` événements (20) tirés au hasard parmi tous ceux de la période,
  pour le taux d'accord global. Le tirage est enregistré (`eval_ratings.in_random`) : il reste
  le même d'une séance à l'autre, même si de nouveaux événements arrivent ;
- **plafonnés** : tous les événements dont la note a été plafonnée par leur type (`type_cap`
  dans `importance_adjustments`). Ce sont les cas difficiles : les mêler à l'échantillon
  aléatoire fausserait le taux d'accord. Un raté ici = une vraie annonce classée « suite ».

Un événement peut appartenir aux deux échantillons ; il n'est noté qu'une fois.

On compare la note de l'utilisateur à la note **finale** (`importance`), celle qui décide des
alertes et des résumés. S'y ajoute le comptage des désaccords sur l'entreprise (le LLM nomme
une autre entreprise que le code ; `multiple` n'en est pas un), sur tous les événements de
la période dont l'entreprise selon le LLM est connue (enregistrée depuis la migration 008).

Les événements retenus : triés par le LLM, à partir de `since`, ni fusionnés (doublons) ni
d'amorçage. Aucun appel au LLM.
"""

from __future__ import annotations

import csv
import io
import random
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from veille.notify import COMPANY_LABELS
from veille.store import Conn

FALSE_ALERT_LLM = 5  # le LLM a donné 5 (alerte immédiate)…
FALSE_ALERT_USER_MAX = 3  # … et l'utilisateur 3 ou moins
MISS_LLM_MAX = 2  # le LLM a donné 2 ou moins…
MISS_USER_MIN = 4  # … et l'utilisateur 4 ou plus
LINKS_SHOWN = 3


@dataclass(frozen=True)
class EvalEvent:
    id: int
    company: str  # détectée par le code (fait foi)
    title: str
    summary: str  # résumé en français, écrit par le LLM
    triaged_at: datetime
    importance: int  # note finale
    llm_importance: int | None  # note brute du LLM
    news_type: str | None
    adjustments: tuple[str, ...]
    llm_company: str | None
    links: tuple[str, ...] = ()

    @property
    def capped(self) -> bool:
        return any(a.startswith("type_cap:") for a in self.adjustments)


@dataclass
class Ratings:
    """Notes de l'utilisateur et appartenance à l'échantillon aléatoire."""

    notes: dict[int, int] = field(default_factory=dict)
    in_random: set[int] = field(default_factory=set)


# --- Base ----------------------------------------------------------------------------------


def period_start(since: date, timezone: str) -> datetime:
    """Minuit, heure de Paris, le jour `since`."""
    return datetime.combine(since, time(0), ZoneInfo(timezone))


def load_events(conn: Conn, start: datetime) -> list[EvalEvent]:
    rows = conn.execute(
        """
        SELECT e.id, e.company,
               COALESCE(e.title, (SELECT a.title FROM articles a WHERE a.event_id = e.id
                                  ORDER BY a.id LIMIT 1), ''),
               COALESCE(e.summary_fr, ''), e.triaged_at, e.importance, e.llm_importance,
               e.news_type, COALESCE(e.importance_adjustments, '{}'), e.llm_company,
               ARRAY(SELECT a.url FROM articles a WHERE a.event_id = e.id
                     ORDER BY CASE a.source_type WHEN 'official' THEN 0 WHEN 'filing' THEN 1
                                WHEN 'status' THEN 2 WHEN 'release' THEN 3 WHEN 'press' THEN 4
                                ELSE 5 END,
                              a.published_at NULLS LAST, a.id
                     LIMIT %s)
        FROM events e
        WHERE e.triggered_by = 'llm' AND e.triaged_at >= %s AND e.merged_into IS NULL
          AND NOT e.bootstrap AND e.importance IS NOT NULL
        ORDER BY e.id
        """,
        (LINKS_SHOWN, start),
    ).fetchall()
    events = []
    for r in rows:
        assert isinstance(r[4], datetime)
        events.append(
            EvalEvent(
                id=int(str(r[0])),
                company=str(r[1]),
                title=str(r[2]),
                summary=str(r[3]),
                triaged_at=r[4],
                importance=int(str(r[5])),
                llm_importance=int(str(r[6])) if r[6] is not None else None,
                news_type=str(r[7]) if r[7] is not None else None,
                adjustments=tuple(str(a) for a in r[8]) if isinstance(r[8], list) else (),
                llm_company=str(r[9]) if r[9] is not None else None,
                links=tuple(str(u) for u in r[10]) if isinstance(r[10], list) else (),
            )
        )
    return events


def load_ratings(conn: Conn) -> Ratings:
    ratings = Ratings()
    for event_id, rating, in_random in conn.execute(
        "SELECT event_id, rating, in_random FROM eval_ratings"
    ).fetchall():
        eid = int(str(event_id))
        if rating is not None:
            ratings.notes[eid] = int(str(rating))
        if in_random:
            ratings.in_random.add(eid)
    return ratings


def save_draw(conn: Conn, event_ids: Iterable[int]) -> None:
    for eid in event_ids:
        conn.execute(
            """
            INSERT INTO eval_ratings (event_id, in_random) VALUES (%s, TRUE)
            ON CONFLICT (event_id) DO UPDATE SET in_random = TRUE
            """,
            (eid,),
        )


def save_rating(conn: Conn, event_id: int, rating: int, now: datetime) -> None:
    conn.execute(
        """
        INSERT INTO eval_ratings (event_id, rating, rated_at) VALUES (%s, %s, %s)
        ON CONFLICT (event_id) DO UPDATE SET rating = EXCLUDED.rating, rated_at = EXCLUDED.rated_at
        """,
        (event_id, rating, now),
    )


# --- Tirage et file de notation ------------------------------------------------------------


def draw_random(population: Sequence[int], already: set[int], size: int, seed: int) -> list[int]:
    """Complète l'échantillon aléatoire jusqu'à `size`, sans toucher aux tirages passés."""
    need = size - len(already.intersection(population))
    if need <= 0:
        return []
    pool = sorted(set(population) - already)
    random.Random(seed).shuffle(pool)
    return sorted(pool[:need])


def queue(events: Sequence[EvalEvent], ratings: Ratings, seed: int) -> list[int]:
    """Événements à noter : l'échantillon aléatoire et les plafonnés, pas encore notés.

    Mélangés, pour que l'ordre ne trahisse pas l'échantillon (donc le plafond du tri).
    """
    todo = sorted(
        e.id
        for e in events
        if e.id not in ratings.notes and (e.id in ratings.in_random or e.capped)
    )
    random.Random(seed).shuffle(todo)
    return todo


# --- Séance de notation --------------------------------------------------------------------


def format_event(event: EvalEvent, position: int, total: int, timezone: str) -> str:
    """Ce que voit l'utilisateur : ni la note, ni le type, ni les ajustements, ni l'entreprise
    selon le LLM. Le résumé du LLM reste affiché (le titre seul est souvent trop court)."""
    day = event.triaged_at.astimezone(ZoneInfo(timezone)).strftime("%d/%m/%Y")
    company = COMPANY_LABELS.get(event.company, event.company)
    lines = [
        f"── Événement {position}/{total} · n° {event.id} ──",
        f"{company} · trié le {day}",
        f"Titre : {event.title}",
        f"Résumé (LLM) : {event.summary or '(aucun)'}",
    ]
    if event.links:
        lines.append("Sources :")
        lines.extend(f"  {url}" for url in event.links)
    return "\n".join(lines)


PROMPT = "Ta note (1 à 5, s = passer, q = quitter) : "


def rate(
    events: Sequence[EvalEvent],
    todo: Sequence[int],
    *,
    ask: Callable[[str], str],
    show: Callable[[str], None],
    save: Callable[[int, int], None],
    timezone: str,
) -> dict[int, int]:
    """Affiche les événements un par un et enregistre chaque note dès qu'elle est donnée
    (une séance interrompue ne perd rien). Renvoie les notes de la séance."""
    by_id = {e.id: e for e in events}
    notes: dict[int, int] = {}
    for position, eid in enumerate(todo, start=1):
        show("")
        show(format_event(by_id[eid], position, len(todo), timezone))
        while True:
            answer = ask(PROMPT).strip().lower()
            if answer in {"1", "2", "3", "4", "5"}:
                notes[eid] = int(answer)
                save(eid, int(answer))
                break
            if answer == "s":
                break
            if answer == "q":
                return notes
            show("Réponse attendue : un chiffre de 1 à 5, s ou q.")
    return notes


# --- Résultats -----------------------------------------------------------------------------


@dataclass(frozen=True)
class SampleResult:
    name: str
    members: int  # événements de l'échantillon
    rated: int  # dont notés
    within_one: int  # accord à 1 point près
    exact: int
    llm_fives: int  # notés 5 par le LLM (base des fausses alertes)
    false_alerts: tuple[int, ...]
    llm_low: int  # notés 2 ou moins par le LLM (base des ratés)
    misses: tuple[int, ...]


def compare(name: str, members: Sequence[EvalEvent], notes: dict[int, int]) -> SampleResult:
    rated = [(e, notes[e.id]) for e in members if e.id in notes]
    return SampleResult(
        name=name,
        members=len(members),
        rated=len(rated),
        within_one=sum(abs(e.importance - me) <= 1 for e, me in rated),
        exact=sum(e.importance == me for e, me in rated),
        llm_fives=sum(e.importance == FALSE_ALERT_LLM for e, _ in rated),
        false_alerts=tuple(
            e.id
            for e, me in rated
            if e.importance == FALSE_ALERT_LLM and me <= FALSE_ALERT_USER_MAX
        ),
        llm_low=sum(e.importance <= MISS_LLM_MAX for e, _ in rated),
        misses=tuple(
            e.id for e, me in rated if e.importance <= MISS_LLM_MAX and me >= MISS_USER_MIN
        ),
    )


@dataclass(frozen=True)
class CompanyResult:
    period_events: int  # événements de la période
    known: int  # dont l'entreprise selon le LLM est enregistrée
    disagreements: tuple[tuple[int, str, str], ...]  # (n°, code, LLM)


def company_disagreements(events: Sequence[EvalEvent]) -> CompanyResult:
    known = [e for e in events if e.llm_company is not None]
    return CompanyResult(
        period_events=len(events),
        known=len(known),
        disagreements=tuple(
            (e.id, e.company, str(e.llm_company))
            for e in known
            if e.llm_company not in (e.company, "multiple")
        ),
    )


@dataclass(frozen=True)
class Report:
    since: date
    generated: datetime
    random: SampleResult
    capped: SampleResult
    company: CompanyResult


def build_report(
    events: Sequence[EvalEvent], ratings: Ratings, *, since: date, now: datetime
) -> Report:
    return Report(
        since=since,
        generated=now,
        random=compare(
            "Échantillon aléatoire", [e for e in events if e.id in ratings.in_random], ratings.notes
        ),
        capped=compare(
            "Événements plafonnés par leur type", [e for e in events if e.capped], ratings.notes
        ),
        company=company_disagreements(events),
    )


def _pct(part: int, whole: int) -> str:
    return f"{round(100 * part / whole)} %" if whole else "—"


def _ids(ids: Iterable[int]) -> str:
    listed = ", ".join(f"n° {i}" for i in ids)
    return f" ({listed})" if listed else ""


def _sample_md(s: SampleResult) -> list[str]:
    lines = [f"## {s.name}", ""]
    lines.append(f"- Événements notés : **{s.rated}** sur {s.members} de l'échantillon.")
    if s.rated == 0:
        return [*lines, ""]
    lines += [
        f"- Accord à 1 point près : **{_pct(s.within_one, s.rated)}** "
        f"({s.within_one} sur {s.rated} notés) ; accord exact : {_pct(s.exact, s.rated)} "
        f"({s.exact} sur {s.rated}).",
        f"- Fausses alertes (LLM à 5, moi à 3 ou moins) : **{len(s.false_alerts)}** "
        f"sur {s.llm_fives} événements notés 5 par le LLM{_ids(s.false_alerts)}.",
        f"- Ratés (LLM à 2 ou moins, moi à 4 ou plus) : **{len(s.misses)}** "
        f"sur {s.llm_low} événements notés 2 ou moins par le LLM{_ids(s.misses)}.",
        "",
    ]
    return lines


def render_markdown(report: Report, timezone: str) -> str:
    tz = ZoneInfo(timezone)
    generated = report.generated.astimezone(tz).strftime("%d/%m/%Y à %H h %M")
    c = report.company
    lines = [
        "# Évaluation du tri LLM",
        "",
        f"Résultats du {generated} (heure de Paris), sur les événements triés par le LLM "
        f"depuis le {report.since:%d/%m/%Y} ({c.period_events} événements, hors doublons "
        "fusionnés). Ma note est comparée à la note finale du tri, celle qui décide des alertes "
        "et des résumés. Généré par `veille eval --report` ; les notes sont dans `notes.csv`.",
        "",
        *_sample_md(report.random),
        *_sample_md(report.capped),
        "## Désaccords sur l'entreprise",
        "",
        f"- **{len(c.disagreements)}** désaccords sur {c.known} événements dont l'entreprise "
        f"selon le LLM est connue ({c.period_events} événements dans la période). Désaccord : "
        "le LLM nomme une autre entreprise que le code (« multiple » n'en est pas un).",
    ]
    lines += [
        f"  - n° {eid} : {COMPANY_LABELS.get(code, code)} pour le code, "
        f"{COMPANY_LABELS.get(llm, llm)} pour le LLM"
        for eid, code, llm in c.disagreements
    ]
    lines += [
        "",
        "## Limites",
        "",
        "- **Le résumé du LLM était affiché pendant la notation**, avec le titre et les liens "
        "(le titre seul est souvent trop court pour juger). Il a pu orienter ma note : "
        "l'accord est peut-être surestimé.",
        f"- **Échantillon aléatoire petit** ({report.random.rated} notés) : un ordre de "
        "grandeur, pas une mesure précise (avec 20 événements, un seul désaccord pèse 5 points).",
        "- **Les plafonnés ne sont pas représentatifs** : ce sont les cas difficiles, par "
        "construction. Leur taux d'accord ne se compare pas à celui de l'échantillon aléatoire.",
        "- **L'entreprise selon le LLM n'est enregistrée que depuis la migration 008** : les "
        "événements triés avant n'entrent pas dans le comptage des désaccords.",
        "",
    ]
    return "\n".join(lines)


CSV_COLUMNS = (
    "event_id", "trie_le", "entreprise_code", "entreprise_llm", "titre", "ma_note",
    "note_finale", "note_brute_llm", "type", "ajustements", "echantillon_aleatoire", "plafonne",
)  # fmt: skip


def render_csv(events: Sequence[EvalEvent], ratings: Ratings, timezone: str) -> str:
    """Une ligne par événement noté."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    tz = ZoneInfo(timezone)
    for e in events:
        if e.id not in ratings.notes:
            continue
        writer.writerow(
            [
                e.id,
                e.triaged_at.astimezone(tz).strftime("%Y-%m-%d %H:%M"),
                e.company,
                e.llm_company or "",
                e.title,
                ratings.notes[e.id],
                e.importance,
                e.llm_importance if e.llm_importance is not None else "",
                e.news_type or "",
                " ".join(e.adjustments),
                "oui" if e.id in ratings.in_random else "non",
                "oui" if e.capped else "non",
            ]
        )
    return buffer.getvalue()


def write_outputs(
    out_dir: Path, report: Report, events: Sequence[EvalEvent], ratings: Ratings, timezone: str
) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    md, notes = out_dir / "resultats.md", out_dir / "notes.csv"
    md.write_text(render_markdown(report, timezone), encoding="utf-8", newline="\n")
    notes.write_text(render_csv(events, ratings, timezone), encoding="utf-8", newline="\n")
    return md, notes


# --- Orchestration (appelée par la CLI) ----------------------------------------------------


def session(
    conn: Conn,
    *,
    since: date,
    sample_size: int,
    seed: int,
    timezone: str,
    now: datetime,
    ask: Callable[[str], str],
    show: Callable[[str], None],
    save: bool = True,
) -> tuple[list[EvalEvent], Ratings]:
    """Une séance : complète le tirage aléatoire, puis fait noter ce qui reste à noter.

    `save=False` (essai sur d'anciens événements) : rien n'est écrit en base, ni le tirage ni
    les notes ; les notes déjà enregistrées sont ignorées.
    """
    events = load_events(conn, period_start(since, timezone))
    ratings = load_ratings(conn) if save else Ratings()
    drawn = draw_random([e.id for e in events], ratings.in_random, sample_size, seed)
    if save:
        save_draw(conn, drawn)
    ratings.in_random.update(drawn)
    todo = queue(events, ratings, seed)
    show(
        f"{len(events)} événements triés depuis le {since:%d/%m/%Y} ; "
        f"{len(todo)} à noter{'' if save else ' (essai : rien ne sera enregistré)'}."
    )

    def store(event_id: int, rating: int) -> None:
        if save:
            save_rating(conn, event_id, rating, now)

    ratings.notes.update(rate(events, todo, ask=ask, show=show, save=store, timezone=timezone))
    return events, ratings


def report(
    conn: Conn, *, since: date, timezone: str, now: datetime
) -> tuple[Report, list[EvalEvent], Ratings]:
    events = load_events(conn, period_start(since, timezone))
    ratings = load_ratings(conn)
    return build_report(events, ratings, since=since, now=now), events, ratings
