from __future__ import annotations

from datetime import UTC, datetime

import pytest

from veille.models import RawItem
from veille.normalize import (
    Normalizer,
    canonical_url,
    display_url,
    html_to_text,
    truncate,
    url_hash,
)
from veille.settings import DEFAULT_TRACKING_PARAMS, CompanyConfig


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://OpenAI.com/news/x/?utm_source=twitter&utm_medium=social&id=3#top",
            "https://openai.com/news/x?id=3",
        ),
        # Double barre oblique réellement présente dans le flux de statut d'OpenAI
        (
            "https://status.openai.com//incidents/01M9771AXPCZWVY3RR7NRE11N6",
            "https://status.openai.com/incidents/01M9771AXPCZWVY3RR7NRE11N6",
        ),
        ("https://example.com:443/", "https://example.com/"),
        ("http://example.com:8080/a", "http://example.com:8080/a"),
    ],
)
def test_canonical_url(url: str, expected: str) -> None:
    assert canonical_url(url) == expected


def test_same_page_same_hash() -> None:
    a = canonical_url("https://openai.com/news/x?utm_campaign=c")
    b = canonical_url("https://openai.com/news/x/")
    assert url_hash(a) == url_hash(b)


def test_html_to_text_strips_tags_scripts_and_spaces() -> None:
    html = "<p>Hello <b>world</b></p><script>alert(1)</script>\n<p>  again </p>"
    assert html_to_text(html) == "Hello world again"


def test_truncate_cuts_on_a_word() -> None:
    assert truncate("un deux trois", 9) == "un deux…"
    assert truncate("court", 10) == "court"


NORMALIZER = Normalizer(
    {
        "nvidia": CompanyConfig(keywords=["nvidia", "jensen huang"]),
        "anthropic": CompanyConfig(keywords=["anthropic", "claude"]),
        "openai": CompanyConfig(keywords=["openai"]),
    },
    max_content_chars=50,
)


def _raw(title: str, content: str | None = None, **kw: object) -> RawItem:
    return RawItem.model_validate(
        {
            "source": "test",
            "source_type": "press",
            "url": "https://example.com/a?utm_source=x",
            "title": title,
            "content": content,
            "published_at": datetime(2026, 12, 7, tzinfo=UTC),
            **kw,
        }
    )


def test_companies_detected_by_keywords_with_word_boundaries() -> None:
    article = NORMALIZER.normalize(_raw("Jensen Huang on OpenAI deal", "<p>Some text</p>"))
    assert article is not None
    assert article.companies == ("nvidia", "openai")
    assert article.url == "https://example.com/a"
    assert article.content == "Some text"
    # "claudette" ne doit pas être pris pour "claude"
    assert NORMALIZER.normalize(_raw("Claudette's bakery opens")) is None


def test_source_company_comes_first_and_is_kept_without_keyword() -> None:
    article = NORMALIZER.normalize(_raw("Quarterly update", companies=("anthropic",)))
    assert article is not None and article.companies == ("anthropic",)
    joint = NORMALIZER.normalize(_raw("Joint statement with OpenAI", companies=("anthropic",)))
    assert joint is not None and joint.companies == ("anthropic", "openai")


def test_unrelated_article_is_ignored() -> None:
    assert NORMALIZER.normalize(_raw("Apple releases a new iPhone")) is None


def test_content_is_truncated() -> None:
    article = NORMALIZER.normalize(_raw("Nvidia news", "mot " * 100))
    assert article is not None and article.content is not None
    assert len(article.content) <= 51 and article.content.endswith("…")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.cnbc.com/2026/12/18/a.html?utm_source=x&__source=rss",
         "https://www.cnbc.com/2026/12/18/a.html?__source=rss"),
        ("https://openai.com/index/x?fbclid=abc&id=3&UTM_Medium=y#top",
         "https://openai.com/index/x?id=3"),
        ("https://news.ycombinator.com/item?id=123&ref=hn", "https://news.ycombinator.com/item?id=123"),
        ("https://blogs.nvidia.com/", "https://blogs.nvidia.com/"),
    ],
)  # fmt: skip
def test_display_url_drops_tracking_parameters(url: str, expected: str) -> None:
    assert display_url(url, DEFAULT_TRACKING_PARAMS) == expected


def test_display_url_does_not_change_the_hash_used_for_dedup() -> None:
    # `canonical_url` ne retire que utm_* : l'empreinte des articles déjà en base ne bouge pas.
    assert canonical_url("https://a.example/x?fbclid=1") == "https://a.example/x?fbclid=1"
