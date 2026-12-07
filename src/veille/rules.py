"""Tri, étage 1 : règles déterministes, sans LLM.

Fonctions pures (ni réseau ni base) : elles prennent un article ou un cours et renvoient un
`RuleHit`, ou None. L'idempotence repose sur `RuleHit.key` : la même situation donne toujours
la même clé, et la base refuse deux événements avec la même clé. On peut donc réévaluer les
règles à chaque exécution sans risque de doublon.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from veille.models import Article, Quote
from veille.settings import Company, RulesConfig

Category = Literal[
    "market", "product", "developer", "business", "regulation", "people", "jobs", "other"
]

Direction = Literal["up", "down"]

NEW_YORK = ZoneInfo("America/New_York")
MARKET_OPEN = time(9, 30)
MARKET_CLOSE = time(16, 0)

COMPANY_NAMES: dict[Company, str] = {
    "nvidia": "Nvidia",
    "anthropic": "Anthropic",
    "openai": "OpenAI",
}

# Rubriques les plus fréquentes d'un 8-K, pour un résumé lisible.
SEC_8K_ITEMS = {
    "1.01": "accord important",
    "1.02": "fin d'un accord important",
    "2.01": "acquisition ou cession",
    "2.02": "résultats financiers",
    "2.05": "plan de restructuration",
    "3.02": "émission d'actions",
    "5.02": "changement de dirigeant ou d'administrateur",
    "5.03": "modification des statuts",
    "5.07": "vote des actionnaires",
    "7.01": "communication au marché",
    "8.01": "autre événement",
}

_SEMVER = re.compile(r"v?(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)(?P<suffix>[-+]\S*)?$")


@dataclass(frozen=True)
class RuleHit:
    rule: str  # nom court de la règle, stocké dans events.triggered_by = "rule:<nom>"
    key: str  # clé d'idempotence (events.rule_key)
    company: Company
    category: Category
    importance: int
    title: str  # court, sans le nom de l'entreprise (la notification le préfixe)
    summary_fr: str
    url: str


# --- Cours de bourse ------------------------------------------------------------------


def session_date(moment: datetime) -> date | None:
    """Date de la séance si le marché US est ouvert à cet instant, sinon None.

    Le marché est ouvert de 9 h 30 à 16 h, heure de New York, du lundi au vendredi. Les jours
    fériés ne sont pas listés ici : un jour férié, le dernier cours date de la veille, et c'est
    l'heure de ce cours, pas l'horloge, qui dit de quelle séance il s'agit.
    """
    local = moment.astimezone(NEW_YORK)
    if local.weekday() >= 5 or not MARKET_OPEN <= local.time() < MARKET_CLOSE:
        return None
    return local.date()


def quote_session(ts: datetime) -> date | None:
    """Séance à laquelle appartient un cours : entre 9 h 30 et 16 h (inclus) un jour de semaine.

    16 h pile compte : c'est l'heure du cours de clôture que renvoie Finnhub après la séance.
    """
    local = ts.astimezone(NEW_YORK)
    if local.weekday() >= 5 or not MARKET_OPEN <= local.time() <= MARKET_CLOSE:
        return None
    return local.date()


def previous_weekday(day: date) -> date:
    step = 3 if day.weekday() == 0 else 1  # lundi → vendredi
    return day - timedelta(days=step)


@dataclass(frozen=True)
class RecordedClose:
    """Cours de clôture d'une séance passée, tel qu'on l'a nous-mêmes enregistré."""

    ts: datetime
    price: float


def reference_close(quote: Quote, recorded: RecordedClose | None, *, tolerance_pct: float) -> float:
    """Clôture précédente à laquelle comparer le cours.

    Par défaut, le champ `pc` de Finnhub. Mais ce champ peut être faux : pour ANT, introduite
    le 19/11/2026, Finnhub renvoyait encore le prix d'introduction (83 $) le 7 décembre, alors
    que la clôture du 4 était à 126 $, d'où une hausse fictive de 39 %. Si on a enregistré
    nous-mêmes la clôture de la séance précédente et qu'elle s'écarte de `pc` de plus de
    `tolerance_pct`, c'est elle qui fait foi.

    Notre clôture n'est retenue que si c'est bien un cours de 16 h, le jour de semaine qui
    précède la séance du cours. Après un jour férié, ou si une séance n'a pas été enregistrée,
    on ne compare pas à une clôture plus ancienne : on reste sur `pc`.
    """
    session = quote_session(quote.ts)
    if recorded is None or session is None:
        return quote.prev_close
    local = recorded.ts.astimezone(NEW_YORK)
    if local.time() != MARKET_CLOSE or local.date() != previous_weekday(session):
        return quote.prev_close
    gap = abs(quote.prev_close - recorded.price) / recorded.price * 100
    return quote.prev_close if gap <= tolerance_pct else recorded.price


_DAYS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
_MONTHS = [
    "janvier", "février", "mars", "avril", "mai", "juin",
    "juillet", "août", "septembre", "octobre", "novembre", "décembre",
]  # fmt: skip


def format_day_fr(day: date) -> str:
    return f"{_DAYS[day.weekday()]} {day.day} {_MONTHS[day.month - 1]}"


def _fmt_pct(value: float) -> str:
    return f"{value:+.1f}".replace(".", ",") + " %"


def _fmt_price(value: float) -> str:
    return f"{value:,.2f}".replace(",", " ").replace(".", ",") + " $"


def _fmt_time_fr(moment: datetime) -> str:
    local = moment.astimezone(NEW_YORK)
    return f"{local.hour} h {local.minute:02d}"


def price_rules(
    quote: Quote,
    *,
    threshold_pct: float,
    now: datetime,
    quote_url: str,
    cfg: RulesConfig,
    prev_close: float | None = None,
) -> list[RuleHit]:
    """Variation par rapport à la clôture précédente au-delà du seuil.

    `prev_close` : clôture de référence (voir `reference_close`), `quote.prev_close` sinon.

    - Pendant la séance du cours : alerte « intraday » (règle `price`).
    - Séance terminée : alerte de **rattrapage** (règle `price_close`), si aucune exécution
      n'a vu le mouvement pendant la séance (cron en retard, machine éteinte, mouvement dans
      la dernière demi-heure…), dans la limite de `price_catchup_max_hours`.

    Le plus haut et le plus bas de la séance (`quote.high`, `quote.low`) comptent aussi : une
    chute brutale résorbée entre deux exécutions est signalée quand même, avec le cours actuel
    pour situer. L'importance se calcule sur le point extrême, mais si seul l'extrême franchit
    le seuil (cours actuel en deçà), elle est plafonnée à `price_extreme_max_importance` : un
    plus haut ou un plus bas peut venir d'une transaction isolée.

    Intraday et rattrapage partagent la même clé : une seule alerte par ticker, par sens et
    par séance. Une chute de 6 % signalée pendant la séance ne donne pas de seconde alerte à
    la clôture, même si elle finit à 12 %. Hausse et baisse ont chacune leur clé : une séance
    qui franchit le seuil dans les deux sens donne deux alertes.
    """
    session = quote_session(quote.ts)
    if session is None:
        return []  # cours hors séance (pré-ouverture, horodatage inattendu)
    close = datetime.combine(session, MARKET_CLOSE, tzinfo=NEW_YORK)
    if now < close:
        if session_date(now) != session:
            return []  # cours de la séance du jour, mais marché pas encore ouvert
        closing = False
    else:
        if now - close > timedelta(hours=cfg.price_catchup_max_hours):
            return []  # trop ancien pour mériter une alerte
        closing = True

    reference = quote.prev_close if prev_close is None else prev_close

    def pct(value: float) -> float:
        return (value - reference) / reference * 100

    change = pct(quote.price)
    # Le cours actuel borne les extrêmes, au cas où Finnhub les renverrait en retard.
    high = max(quote.price, quote.high) if quote.high else quote.price
    low = min(quote.price, quote.low) if quote.low else quote.price
    hits: list[RuleHit] = []
    directions: tuple[tuple[Direction, float], ...] = (("up", high), ("down", low))
    for direction, extreme in directions:
        peak = pct(extreme)
        sign = 1 if direction == "up" else -1
        if sign * peak < threshold_pct:
            continue
        hits.append(
            _price_hit(
                quote, cfg, session=session, closing=closing, direction=direction,
                reference=reference, change=change, peak=peak, extreme=extreme,
                current_crosses=sign * change >= threshold_pct,
                url=quote_url.format(ticker=quote.ticker),
            )
        )  # fmt: skip
    return hits


def _price_hit(
    quote: Quote,
    cfg: RulesConfig,
    *,
    session: date,
    closing: bool,
    direction: Direction,
    reference: float,
    change: float,  # variation du cours actuel (ou de clôture), en %
    peak: float,  # variation du point extrême dans ce sens (plus haut ou plus bas), en %
    extreme: float,
    current_crosses: bool,  # le cours actuel franchit-il le seuil à lui seul ?
    url: str,
) -> RuleHit:
    importance = (
        cfg.price_critical_importance
        if abs(peak) >= cfg.price_critical_pct
        else cfg.price_importance
    )
    if not current_crosses:
        importance = min(importance, cfg.price_extreme_max_importance)
    name = COMPANY_NAMES[quote.company]
    extreme_label = "plus haut" if direction == "up" else "plus bas"
    day = format_day_fr(session)
    if current_crosses:
        trend = "en hausse" if direction == "up" else "en baisse"
        size = _fmt_pct(change).lstrip("+-")
        if closing:
            title = f"{quote.ticker} a clôturé {trend} de {size}"
            moment = f"clôture du {day} à {_fmt_pct(change)}"
        else:
            title = f"{quote.ticker} {trend} de {size}"
            moment = _fmt_pct(change)
        detail = ""
        if round(peak, 1) != round(change, 1):
            detail = f" {extreme_label.capitalize()} de séance : {_fmt_pct(peak)}."
    else:
        title = f"{quote.ticker} a touché {_fmt_pct(peak)} en séance"
        if closing:
            title += f" ({day})"
            moment = (
                f"{extreme_label} de séance du {day} à {_fmt_pct(peak)} "
                f"({_fmt_price(extreme)}), clôture à {_fmt_pct(change)}"
            )
        else:
            moment = (
                f"{extreme_label} de séance à {_fmt_pct(peak)} ({_fmt_price(extreme)}), "
                f"{_fmt_pct(change)} à {_fmt_time_fr(quote.ts)}"
            )
        detail = ""
    return RuleHit(
        rule="price_close" if closing else "price",
        key=f"price:{quote.ticker}:{direction}:{session.isoformat()}",
        company=quote.company,
        category="market",
        importance=importance,
        title=title,
        summary_fr=(
            f"Action {name} ({quote.ticker}) : {moment} par rapport à la clôture "
            f"précédente ({_fmt_price(reference)} → {_fmt_price(quote.price)}).{detail} "
            "Information de marché, pas un conseil d'investissement."
        ),
        url=url,
    )


# --- Articles -------------------------------------------------------------------------


def _primary_company(article: Article) -> Company:
    return article.companies[0]


def filing_rule(article: Article, importance_by_form: dict[str, int]) -> RuleHit | None:
    form = article.meta.get("form", "")
    importance = importance_by_form.get(form)
    if article.source_type != "filing" or importance is None:
        return None
    company = _primary_company(article)
    items = [i.strip() for i in article.meta.get("items", "").split(",") if i.strip()]
    labels = [SEC_8K_ITEMS[i] for i in items if i in SEC_8K_ITEMS]
    detail = f" ({', '.join(labels)})" if labels else ""
    return RuleHit(
        rule="filing",
        key=f"filing:{article.url_hash}",
        company=company,
        category="market" if form.startswith("S-1") else "business",
        importance=importance,
        title=f"Dépôt SEC {form}" + (f" : {labels[0]}" if labels else ""),
        summary_fr=f"{COMPANY_NAMES[company]} a déposé un formulaire {form} à la SEC{detail}.",
        url=article.url,
    )


def status_rule(article: Article, keywords: list[str], importance: int) -> RuleHit | None:
    if article.source_type != "status":
        return None
    text = f"{article.title} {article.content or ''}".lower()
    if not any(k.lower() in text for k in keywords):
        return None
    company = _primary_company(article)
    return RuleHit(
        rule="status",
        key=f"status:{article.url_hash}",
        company=company,
        category="developer",
        importance=importance,
        title=f"Panne majeure : {article.title}",
        summary_fr=f"Panne majeure signalée sur la page de statut : {article.title}",
        url=article.url,
    )


def parse_semver(version: str) -> tuple[int, int, int, str] | None:
    match = _SEMVER.search(version.strip())
    if match is None:
        return None
    return (
        int(match.group("major")),
        int(match.group("minor")),
        int(match.group("patch")),
        match.group("suffix") or "",
    )


def is_major_release(version: str) -> bool:
    """X.0.0 avec X ≥ 1, hors préversion (1.0.0-rc1 ne compte pas)."""
    parsed = parse_semver(version)
    if parsed is None:
        return False
    major, minor, patch, suffix = parsed
    return major >= 1 and minor == 0 and patch == 0 and not suffix.startswith("-")


def sdk_major_rule(article: Article, importance: int) -> RuleHit | None:
    if article.source_type != "release" or article.meta.get("prerelease") == "true":
        return None
    version = article.meta.get("version", "")
    if not is_major_release(version):
        return None
    company = _primary_company(article)
    repo = article.meta.get("repo", "")
    return RuleHit(
        rule="sdk_major",
        key=f"sdk_major:{article.url_hash}",
        company=company,
        category="developer",
        importance=importance,
        title=f"{repo.split('/')[-1]} {version} : nouvelle version majeure",
        summary_fr=(
            f"Nouvelle version majeure du SDK {repo} ({version}) : "
            "attention aux changements incompatibles."
        ),
        url=article.url,
    )


def evaluate_article(article: Article, cfg: RulesConfig) -> list[RuleHit]:
    hits = [
        filing_rule(article, cfg.filing_importance),
        status_rule(article, cfg.status_major_keywords, cfg.status_major_importance),
        sdk_major_rule(article, cfg.sdk_major_importance),
    ]
    return [hit for hit in hits if hit is not None]
