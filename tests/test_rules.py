from __future__ import annotations

from datetime import UTC, datetime

import pytest

from veille.models import Article, Quote
from veille.normalize import url_hash
from veille.rules import (
    RuleHit,
    evaluate_article,
    is_major_release,
    price_rule,
    session_date,
)
from veille.settings import RulesConfig

RULES = RulesConfig(
    filing_importance={"8-K": 4, "S-1": 5},
    status_major_keywords=["major outage", "full outage"],
)
QUOTE_URL = "https://finance.yahoo.com/quote/{ticker}"

# Lundi 7 décembre 2026. New York est en UTC-5 en décembre : 9 h 30 = 14 h 30 UTC.
OPEN_UTC = datetime(2026, 12, 7, 14, 30, tzinfo=UTC)
MIDDAY_UTC = datetime(2026, 12, 7, 17, 0, tzinfo=UTC)
CLOSE_UTC = datetime(2026, 12, 7, 21, 0, tzinfo=UTC)


def _quote(price: float, prev_close: float = 100.0, ts: datetime = MIDDAY_UTC) -> Quote:
    return Quote(ticker="NVDA", company="nvidia", price=price, prev_close=prev_close, ts=ts)


def _price(quote: Quote, now: datetime = MIDDAY_UTC, threshold: float = 5.0) -> RuleHit | None:
    return price_rule(quote, threshold_pct=threshold, now=now, quote_url=QUOTE_URL, cfg=RULES)


# --- Séance -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("moment", "open_"),
    [
        (datetime(2026, 12, 7, 14, 29, tzinfo=UTC), False),  # 9 h 29 à New York
        (OPEN_UTC, True),  # 9 h 30
        (datetime(2026, 12, 7, 20, 59, tzinfo=UTC), True),  # 15 h 59
        (CLOSE_UTC, False),  # 16 h : fermé
        (datetime(2026, 12, 5, 17, 0, tzinfo=UTC), False),  # samedi
        (datetime(2026, 7, 6, 13, 30, tzinfo=UTC), True),  # été (UTC-4) : 9 h 30 = 13 h 30 UTC
    ],
)
def test_session_date(moment: datetime, open_: bool) -> None:
    assert (session_date(moment) is not None) is open_


# --- Variation de cours -----------------------------------------------------------------


def test_drop_above_threshold_triggers_down_alert() -> None:
    hit = _price(_quote(94.0))
    assert hit is not None
    assert hit.key == "price:NVDA:down:2026-12-07"
    assert hit.importance == 4
    assert hit.category == "market"
    assert hit.title == "NVDA en baisse de 6,0 %"
    assert "-6,0 %" in hit.summary_fr and "pas un conseil d'investissement" in hit.summary_fr
    assert hit.url == "https://finance.yahoo.com/quote/NVDA"


def test_rise_has_its_own_key() -> None:
    hit = _price(_quote(106.0))
    assert hit is not None and hit.key == "price:NVDA:up:2026-12-07"


def test_below_threshold_does_nothing() -> None:
    assert _price(_quote(96.0)) is None
    assert _price(_quote(94.0), threshold=8.0) is None  # seuil par ticker (ANT : 8 %)


def test_crash_beyond_critical_threshold_is_importance_5() -> None:
    hit = _price(_quote(88.0))
    assert hit is not None and hit.importance == 5


def test_same_session_same_key_whatever_the_size_of_the_move() -> None:
    """Une alerte par ticker, par sens et par séance : la clé ne dépend pas de l'ampleur."""
    first = _price(_quote(94.0), now=datetime(2026, 12, 7, 15, 0, tzinfo=UTC))
    later = _price(_quote(88.0, ts=CLOSE_UTC.replace(hour=20)), now=CLOSE_UTC.replace(hour=20))
    assert first is not None and later is not None
    assert first.key == later.key


def test_nothing_before_the_open() -> None:
    """Cours horodaté avant 9 h 30 (pré-ouverture) : ni intraday ni rattrapage."""
    premarket = datetime(2026, 12, 7, 13, 0, tzinfo=UTC)  # 8 h à New York
    assert _price(_quote(90.0, ts=premarket), now=premarket) is None


# --- Rattrapage des clôtures ratées -----------------------------------------------------

FRIDAY_CLOSE = datetime(2026, 12, 4, 21, 0, tzinfo=UTC)  # vendredi 16 h à New York
MONDAY_PREOPEN = datetime(2026, 12, 7, 13, 20, tzinfo=UTC)  # lundi 8 h 20 à New York


def test_missed_friday_close_is_caught_up_on_monday() -> None:
    """Cas réel : NVDA à -7,81 % vendredi, aucune exécution pendant la séance."""
    quote = _quote(138.81, prev_close=150.57, ts=FRIDAY_CLOSE)
    hit = _price(quote, now=MONDAY_PREOPEN)
    assert hit is not None
    assert hit.rule == "price_close"
    assert hit.key == "price:NVDA:down:2026-12-04"  # clé de la séance de vendredi
    assert hit.title == "NVDA a clôturé en baisse de 7,8 %"
    assert "clôture du vendredi 4 décembre à -7,8 %" in hit.summary_fr
    assert "150,57 $ → 138,81 $" in hit.summary_fr
    assert hit.importance == 4


def test_close_below_threshold_is_not_caught_up() -> None:
    quote = _quote(126.0, prev_close=121.04, ts=FRIDAY_CLOSE)  # ANT +4,1 %, seuil 8 %
    assert _price(quote, now=MONDAY_PREOPEN, threshold=8.0) is None


def test_catch_up_right_after_the_close() -> None:
    hit = _price(_quote(90.0, ts=CLOSE_UTC), now=datetime(2026, 12, 7, 23, 0, tzinfo=UTC))
    assert hit is not None and hit.rule == "price_close" and hit.importance == 5


def test_intraday_and_close_share_the_same_key() -> None:
    """Une chute signalée pendant la séance n'est pas re-signalée à la clôture."""
    intraday = _price(_quote(94.0, ts=MIDDAY_UTC), now=MIDDAY_UTC)
    closing = _price(_quote(88.0, ts=CLOSE_UTC), now=datetime(2026, 12, 7, 22, 0, tzinfo=UTC))
    assert intraday is not None and closing is not None
    assert (intraday.rule, closing.rule) == ("price", "price_close")
    assert intraday.key == closing.key


def test_holiday_catches_up_previous_session_once() -> None:
    """Jour férié : marché « ouvert » à l'horloge, dernier cours de la veille. Le rattrapage
    porte la clé de la veille, donc il ne se répète pas les jours suivants."""
    friday = datetime(2026, 12, 4, 20, 59, tzinfo=UTC)
    hit = _price(_quote(90.0, ts=friday), now=MIDDAY_UTC)
    assert hit is not None and hit.key == "price:NVDA:down:2026-12-04"


def test_catch_up_has_a_maximum_age() -> None:
    quote = _quote(90.0, ts=FRIDAY_CLOSE)
    assert _price(quote, now=datetime(2026, 12, 8, 20, 0, tzinfo=UTC)) is not None  # 95 h
    assert _price(quote, now=datetime(2026, 12, 8, 22, 0, tzinfo=UTC)) is None  # 97 h


# --- Règles sur les articles ------------------------------------------------------------


def _article(
    source_type: str, title: str = "t", content: str | None = None, **meta: str
) -> Article:
    url = f"https://example.com/{title.replace(' ', '-')}"
    return Article.model_validate(
        {
            "url": url,
            "url_hash": url_hash(url),
            "title": title,
            "content": content,
            "published_at": MIDDAY_UTC,
            "source": "test",
            "source_type": source_type,
            "companies": ("nvidia",),
            "meta": meta,
        }
    )


def test_8k_is_importance_4_with_readable_items() -> None:
    [hit] = evaluate_article(_article("filing", form="8-K", items="2.02,9.01"), RULES)
    assert hit.rule == "filing" and hit.importance == 4 and hit.category == "business"
    assert hit.title == "Dépôt SEC 8-K : résultats financiers"
    assert "résultats financiers" in hit.summary_fr
    assert hit.key.startswith("filing:")


def test_s1_is_importance_5() -> None:
    [hit] = evaluate_article(_article("filing", form="S-1"), RULES)
    assert hit.importance == 5 and hit.category == "market"


def test_form_4_and_amendments_trigger_nothing() -> None:
    assert evaluate_article(_article("filing", form="4"), RULES) == []
    assert evaluate_article(_article("filing", form="S-1MEF"), RULES) == []


def test_major_outage_on_status_page() -> None:
    [hit] = evaluate_article(
        _article("status", "API unavailable", "Affected components API (Full outage)"), RULES
    )
    assert hit.rule == "status" and hit.importance == 5
    assert hit.title == "Panne majeure : API unavailable"


def test_ordinary_incident_triggers_nothing() -> None:
    article = _article("status", "Elevated errors", "Degraded performance on Claude Haiku")
    assert evaluate_article(article, RULES) == []


def test_outage_keywords_ignored_outside_status_pages() -> None:
    assert evaluate_article(_article("press", "A major outage hit X"), RULES) == []


@pytest.mark.parametrize(
    ("version", "major"),
    [
        ("v4.0.0", True),
        ("2.0.0", True),
        ("v3.65.0", False),
        ("v4.0.1", False),
        ("0.0.0", False),
        ("v5.0.0-rc.1", False),
        ("v5.0.0+build.7", True),
        ("pas-une-version", False),
    ],
)
def test_is_major_release(version: str, major: bool) -> None:
    assert is_major_release(version) is major


def test_sdk_major_release() -> None:
    article = _article(
        "release", "openai-python v4.0.0", repo="openai/openai-python", version="v4.0.0"
    )
    [hit] = evaluate_article(article, RULES)
    assert hit.rule == "sdk_major" and hit.importance == 4 and hit.category == "developer"
    assert hit.title == "openai-python v4.0.0 : nouvelle version majeure"


def test_sdk_prerelease_is_ignored() -> None:
    article = _article("release", "x", repo="o/r", version="v4.0.0", prerelease="true")
    assert evaluate_article(article, RULES) == []
