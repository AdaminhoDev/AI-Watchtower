"""Collecteurs testés sur de vraies réponses enregistrées (tests/fixtures), sans réseau."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import httpx
import pytest
import respx

from tests.conftest import fixture_bytes
from veille.collectors.base import CollectorConfigError
from veille.collectors.edgar import EdgarCollector, check_user_agent
from veille.collectors.github import GithubReleasesCollector
from veille.collectors.hn import HackerNewsCollector
from veille.collectors.html_diff import HtmlDiffCollector
from veille.collectors.prices import PricesCollector
from veille.collectors.rss import RssCollector
from veille.http import Http, RobotsDisallowedError
from veille.settings import (
    EdgarConfig,
    EdgarNameWatch,
    GithubRepoConfig,
    HackerNewsConfig,
    HackerNewsQuery,
    HtmlPageConfig,
    PricesConfig,
    RssFeedConfig,
    TickerConfig,
)

UA = "ai-watchtower-test/0.1 (contact: test@example.com)"
LONG_AGO = datetime(2020, 1, 1, tzinfo=UTC)


@pytest.fixture
async def http() -> AsyncIterator[Http]:
    async with httpx.AsyncClient() as client:
        yield Http(client, UA)


def _allow_robots(*origins: str) -> None:
    for origin in origins:
        respx.get(f"{origin}/robots.txt").mock(return_value=httpx.Response(404))


# --- RSS --------------------------------------------------------------------------------


@respx.mock
async def test_rss_official_feed(http: Http) -> None:
    _allow_robots("https://openai.com")
    route = respx.get("https://openai.com/news/rss.xml").mock(
        return_value=httpx.Response(200, content=fixture_bytes("rss_openai_news.xml"))
    )
    cfg = RssFeedConfig(name="openai-news", url="https://openai.com/news/rss.xml", company="openai")
    items = await RssCollector(cfg, http).fetch(LONG_AGO)

    assert len(items) == 6
    first = items[0]
    assert first.source == "rss:openai-news" and first.source_type == "official"
    assert first.companies == ("openai",)
    assert first.title.startswith("Joint statement from OpenAI")
    assert first.published_at == datetime(2026, 12, 5, 9, 0, tzinfo=UTC)
    assert route.calls.last.request.headers["User-Agent"] == UA


@respx.mock
async def test_rss_since_filters_old_entries(http: Http) -> None:
    _allow_robots("https://openai.com")
    respx.get("https://openai.com/news/rss.xml").mock(
        return_value=httpx.Response(200, content=fixture_bytes("rss_openai_news.xml"))
    )
    cfg = RssFeedConfig(name="o", url="https://openai.com/news/rss.xml", company="openai")
    items = await RssCollector(cfg, http).fetch(datetime(2026, 12, 5, tzinfo=UTC))
    assert [i.title[:17] for i in items] == ["Joint statement f"]


@respx.mock
async def test_rss_status_feed_keeps_full_text(http: Http) -> None:
    _allow_robots("https://status.claude.com")
    respx.get("https://status.claude.com/history.rss").mock(
        return_value=httpx.Response(200, content=fixture_bytes("status_claude.rss"))
    )
    cfg = RssFeedConfig(
        name="anthropic-status",
        url="https://status.claude.com/history.rss",
        company="anthropic",
        source_type="status",
    )
    items = await RssCollector(cfg, http).fetch(LONG_AGO)
    assert len(items) == 6 and all(i.source_type == "status" for i in items)
    assert items[0].content is not None and "Resolved" in items[0].content


@respx.mock
async def test_rss_respects_robots_txt(http: Http) -> None:
    respx.get("https://blocked.example/robots.txt").mock(
        return_value=httpx.Response(200, text="User-agent: *\nDisallow: /feed")
    )
    feed = respx.get("https://blocked.example/feed").mock(return_value=httpx.Response(200))
    cfg = RssFeedConfig(name="b", url="https://blocked.example/feed")
    with pytest.raises(RobotsDisallowedError):
        await RssCollector(cfg, http).fetch(LONG_AGO)
    assert not feed.called


# --- Client HTTP ------------------------------------------------------------------------


@respx.mock
async def test_robots_unreachable_means_disallowed(http: Http) -> None:
    respx.get("https://down.example/robots.txt").mock(return_value=httpx.Response(503))
    assert await http.allowed("https://down.example/page") is False


@respx.mock
async def test_robots_is_fetched_once_per_site(http: Http) -> None:
    robots = respx.get("https://site.example/robots.txt").mock(return_value=httpx.Response(404))
    assert await http.allowed("https://site.example/a")
    assert await http.allowed("https://site.example/b")
    assert robots.call_count == 1


@respx.mock
async def test_get_retries_server_errors_but_not_client_errors(http: Http) -> None:
    flaky = respx.get("https://api.example/flaky").mock(
        side_effect=[httpx.Response(502), httpx.Response(200, json={})]
    )
    await http.get("https://api.example/flaky")
    assert flaky.call_count == 2

    missing = respx.get("https://api.example/missing").mock(return_value=httpx.Response(404))
    with pytest.raises(httpx.HTTPStatusError):
        await http.get("https://api.example/missing")
    assert missing.call_count == 1


# --- Page HTML sans RSS (Anthropic) -----------------------------------------------------

ANTHROPIC_NEWS = HtmlPageConfig(
    name="anthropic-news",
    url="https://www.anthropic.com/news",
    company="anthropic",
    link_pattern=r"^/news/[\w-]+/?$",
    exclude_paths=[
        "/news/announcements", "/news/features", "/news/partnerships", "/news/policy",
        "/news/product", "/news/safeguards", "/news/security",
    ],
)  # fmt: skip


@respx.mock
async def test_html_diff_extracts_articles_not_section_pages(http: Http) -> None:
    _allow_robots("https://www.anthropic.com")
    respx.get("https://www.anthropic.com/news").mock(
        return_value=httpx.Response(200, content=fixture_bytes("anthropic_news.html"))
    )
    items = await HtmlDiffCollector(ANTHROPIC_NEWS, http).fetch(LONG_AGO)
    urls = [i.url for i in items]

    assert len(urls) == len(set(urls)) == 22  # 29 liens uniques, moins 7 rubriques
    assert "https://www.anthropic.com/news/s1-sec" in urls
    assert not any(u.endswith(("/news/announcements", "/news/policy")) for u in urls)
    titles = {i.url.rsplit("/", 1)[-1]: i.title for i in items}
    assert titles["ipo-close"].startswith("Anthropic announces closing of initial public")
    assert all(i.companies == ("anthropic",) and i.published_at is None for i in items)


# --- GitHub Releases --------------------------------------------------------------------


@respx.mock
async def test_github_releases(http: Http) -> None:
    route = respx.get("https://api.github.com/repos/openai/openai-python/releases").mock(
        return_value=httpx.Response(
            200, content=fixture_bytes("github_releases_openai_python.json")
        )
    )
    cfg = GithubRepoConfig(repo="openai/openai-python", company="openai")
    items = await GithubReleasesCollector(cfg, http, token="ghp_x").fetch(LONG_AGO)

    assert len(items) == 6
    assert items[0].meta == {
        "repo": "openai/openai-python",
        "tag": "v3.65.0",
        "version": "v3.65.0",
        "prerelease": "false",
    }
    assert items[0].source_type == "release"
    assert route.calls.last.request.headers["Authorization"] == "Bearer ghp_x"


@respx.mock
async def test_github_tag_prefix_keeps_only_main_package(http: Http) -> None:
    respx.get("https://api.github.com/repos/anthropics/anthropic-sdk-typescript/releases").mock(
        return_value=httpx.Response(200, content=fixture_bytes("github_releases_anthropic_ts.json"))
    )
    cfg = GithubRepoConfig(
        repo="anthropics/anthropic-sdk-typescript", company="anthropic", tag_prefix="sdk-v"
    )
    items = await GithubReleasesCollector(cfg, http).fetch(LONG_AGO)
    assert items and all(i.meta["tag"].startswith("sdk-v") for i in items)
    assert items[0].meta["version"] == "1.17.0"


# --- SEC EDGAR --------------------------------------------------------------------------


@pytest.mark.parametrize("ua", ["ai-watchtower/0.1", "ai-watchtower/0.1 (contact: moi)"])
def test_edgar_refuses_user_agent_without_email(ua: str) -> None:
    with pytest.raises(CollectorConfigError, match="e-mail"):
        check_user_agent(ua)


def test_edgar_collector_does_not_start_without_email() -> None:
    http = Http(httpx.AsyncClient(), "ai-watchtower/0.1")
    with pytest.raises(CollectorConfigError):
        EdgarCollector(EdgarConfig(tickers={"NVDA": "nvidia"}), http)


@respx.mock
async def test_edgar_listed_companies(http: Http) -> None:
    respx.get("https://www.sec.gov/files/company_tickers.json").mock(
        return_value=httpx.Response(200, content=fixture_bytes("sec_company_tickers.json"))
    )
    respx.get("https://data.sec.gov/submissions/CIK0001045810.json").mock(
        return_value=httpx.Response(200, content=fixture_bytes("sec_submissions_nvda.json"))
    )
    respx.get("https://data.sec.gov/submissions/CIK0002130357.json").mock(
        return_value=httpx.Response(200, content=fixture_bytes("sec_submissions_ant.json"))
    )
    cfg = EdgarConfig(tickers={"NVDA": "nvidia", "ANT": "anthropic"}, forms=["8-K"])
    items = await EdgarCollector(cfg, http).fetch(datetime(2026, 11, 20, tzinfo=UTC))

    by_ticker = {i.meta["ticker"]: i for i in items}
    assert set(by_ticker) == {"NVDA", "ANT"}
    nvda = by_ticker["NVDA"]
    assert nvda.url == (
        "https://www.sec.gov/Archives/edgar/data/1045810/000104581026000090/nvda-20261122.htm"
    )
    assert nvda.companies == ("nvidia",) and nvda.source_type == "filing"
    assert nvda.meta["form"] == "8-K"
    assert nvda.published_at == datetime(2026, 11, 23, 13, 57, 54, tzinfo=UTC)
    assert by_ticker["ANT"].companies == ("anthropic",)


@respx.mock
async def test_edgar_unknown_ticker_is_skipped(http: Http) -> None:
    respx.get("https://www.sec.gov/files/company_tickers.json").mock(
        return_value=httpx.Response(200, content=fixture_bytes("sec_company_tickers.json"))
    )
    cfg = EdgarConfig(tickers={"ZZZZ": "openai"}, forms=["8-K"])
    assert await EdgarCollector(cfg, http).fetch(LONG_AGO) == []


@respx.mock
async def test_edgar_watch_by_name_keeps_exact_form_and_name(http: Http) -> None:
    route = respx.get("https://www.sec.gov/cgi-bin/browse-edgar").mock(
        return_value=httpx.Response(
            200, content=fixture_bytes("edgar_current_openai_SYNTHETIQUE.atom")
        )
    )
    cfg = EdgarConfig(name_watch=[EdgarNameWatch(name="OpenAI", company="openai")])
    items = await EdgarCollector(cfg, http).fetch(LONG_AGO)

    # Ni le S-1MEF (autre formulaire) ni « OpenAIRE Foundation » (autre entreprise)
    assert [(i.title, i.meta["form"]) for i in items] == [
        ("OpenAI Group PBC : formulaire S-1", "S-1")
    ]
    assert items[0].companies == ("openai",)
    params = route.calls.last.request.url.params
    assert params["action"] == "getcurrent" and params["type"] == "S-1"
    assert params["company"] == "OpenAI"


@respx.mock
async def test_edgar_real_current_feed_has_no_openai(http: Http) -> None:
    respx.get("https://www.sec.gov/cgi-bin/browse-edgar").mock(
        return_value=httpx.Response(200, content=fixture_bytes("edgar_current_s1.atom"))
    )
    cfg = EdgarConfig(name_watch=[EdgarNameWatch(name="OpenAI", company="openai")])
    assert await EdgarCollector(cfg, http).fetch(LONG_AGO) == []


# --- Finnhub ----------------------------------------------------------------------------

PRICES = PricesConfig(
    tickers={
        "NVDA": TickerConfig(company="nvidia", threshold_pct=5),
        "ANT": TickerConfig(company="anthropic", threshold_pct=8),
    }
)


def test_prices_collector_requires_api_key() -> None:
    with pytest.raises(CollectorConfigError, match="FINNHUB_API_KEY"):
        PricesCollector(PRICES, Http(httpx.AsyncClient(), UA), None)


@respx.mock
async def test_prices_quotes_and_unknown_or_failing_symbols(http: Http) -> None:
    def quote(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Finnhub-Token"] == "fh_key"
        assert "fh_key" not in str(request.url)  # la clé n'est jamais dans l'URL
        if request.url.params["symbol"] == "NVDA":
            return httpx.Response(200, content=fixture_bytes("finnhub_quote_nvda_SYNTHETIQUE.json"))
        return httpx.Response(200, json={"c": 0, "d": None, "dp": None, "pc": 0, "t": 0})

    respx.get("https://finnhub.io/api/v1/quote").mock(side_effect=quote)
    quotes = await PricesCollector(PRICES, http, "fh_key").fetch_quotes()

    assert len(quotes) == 1  # ANT renvoie des zéros : symbole ignoré
    [nvda] = quotes
    assert (nvda.ticker, nvda.company, nvda.price, nvda.prev_close) == (
        "NVDA",
        "nvidia",
        171.5,
        182.8,
    )
    assert nvda.ts == datetime.fromtimestamp(1796660400, tz=UTC)
    assert (nvda.high, nvda.low) == (183.1, 170.2)  # plus haut et plus bas de séance


@respx.mock
async def test_prices_failure_on_one_ticker_keeps_the_others(http: Http) -> None:
    def quote(request: httpx.Request) -> httpx.Response:
        if request.url.params["symbol"] == "NVDA":
            return httpx.Response(403)
        return httpx.Response(200, content=json.dumps({"c": 30, "pc": 28, "t": 1796660400}))

    respx.get("https://finnhub.io/api/v1/quote").mock(side_effect=quote)
    quotes = await PricesCollector(PRICES, http, "k").fetch_quotes()
    assert [q.ticker for q in quotes] == ["ANT"]
    assert (quotes[0].high, quotes[0].low) == (None, None)  # absents : inconnus


# --- Hacker News ------------------------------------------------------------------------


@respx.mock
async def test_hn_keeps_stories_above_min_points(http: Http) -> None:
    _allow_robots("https://hn.algolia.com")
    route = respx.get("https://hn.algolia.com/api/v1/search_by_date").mock(
        return_value=httpx.Response(200, content=fixture_bytes("hn_search_nvidia.json"))
    )
    cfg = HackerNewsConfig(
        min_points=100, queries=[HackerNewsQuery(query="nvidia", company="nvidia")]
    )
    since = datetime(2026, 12, 1, tzinfo=UTC)
    items = await HackerNewsCollector(cfg, http).fetch(since)

    params = route.calls.last.request.url.params
    assert params["query"] == "nvidia" and params["tags"] == "story"
    assert params["numericFilters"] == f"points>=100,created_at_i>{int(since.timestamp())}"
    # 6 histoires dans la réponse enregistrée, dont une à 59 points : écartée.
    assert len(items) == 5
    top = next(i for i in items if i.meta["points"] == "568")
    assert top.title == "Nvidia partners with SpaceX to launch datacenters into space"
    assert top.url.startswith("https://www.nextplatform.com/")  # le lien d'origine, pas HN
    assert top.meta["discussion"] == "https://news.ycombinator.com/item?id=50730556"
    assert all(i.source_type == "community" and i.companies == ("nvidia",) for i in items)


@respx.mock
async def test_hn_story_without_link_points_to_discussion(http: Http) -> None:
    _allow_robots("https://hn.algolia.com")
    hit = {
        "objectID": "1",
        "title": "Ask HN: Anthropic ?",
        "points": 150,
        "created_at_i": 1796000000,
    }
    respx.get("https://hn.algolia.com/api/v1/search_by_date").mock(
        return_value=httpx.Response(200, json={"hits": [hit]})
    )
    cfg = HackerNewsConfig(queries=[HackerNewsQuery(query="anthropic")])
    (item,) = await HackerNewsCollector(cfg, http).fetch(LONG_AGO)
    assert item.url == "https://news.ycombinator.com/item?id=1"
    assert item.companies == ()  # rattachée par mots-clés à la normalisation
