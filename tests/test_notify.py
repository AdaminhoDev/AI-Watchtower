from __future__ import annotations

import io
import json
from datetime import UTC, datetime

import httpx
import pytest
import respx

from veille.notify import (
    ConsoleNotifier,
    Notification,
    NotifierConfigError,
    NtfyNotifier,
    alert_notification,
    build_notifiers,
    in_quiet_hours,
)
from veille.settings import NotifyConfig, Settings
from veille.store import PendingAlert

MSG = Notification(
    title="🚨 Nvidia : chute de 6 %",
    body="NVDA recule de 6,2 % par rapport à la clôture précédente.",
    priority=5,
    tags=["chart_with_downwards_trend"],
    click_url="https://example.com/a",
    links=["https://example.com/a", "https://example.com/b"],
)


@respx.mock
async def test_ntfy_posts_json_with_all_fields() -> None:
    route = respx.post("https://ntfy.example.org/").mock(return_value=httpx.Response(200))
    await NtfyNotifier("https://ntfy.example.org/", "topic-x", "tk_secret", user_agent="ua").send(
        MSG
    )

    assert route.call_count == 1
    request = route.calls.last.request
    assert request.headers["Authorization"] == "Bearer tk_secret"
    assert request.headers["User-Agent"] == "ua"
    body = json.loads(request.content)
    assert body["topic"] == "topic-x"
    assert body["title"] == "🚨 Nvidia : chute de 6 %"  # accents et emojis intacts
    assert body["priority"] == 5
    assert body["tags"] == ["chart_with_downwards_trend"]
    assert body["click"] == "https://example.com/a"
    assert "https://example.com/b" in body["message"]


@respx.mock
async def test_ntfy_without_token_has_no_auth_header() -> None:
    route = respx.post("https://ntfy.sh/").mock(return_value=httpx.Response(200))
    await NtfyNotifier("https://ntfy.sh", "t").send(Notification(title="t", body="b"))
    request = route.calls.last.request
    assert "Authorization" not in request.headers
    body = json.loads(request.content)
    assert "click" not in body and "tags" not in body


@respx.mock
async def test_ntfy_retries_on_server_error() -> None:
    route = respx.post("https://ntfy.sh/").mock(
        side_effect=[httpx.Response(503), httpx.Response(200)]
    )
    await NtfyNotifier("https://ntfy.sh", "t").send(MSG)
    assert route.call_count == 2


@respx.mock
async def test_ntfy_does_not_retry_on_client_error() -> None:
    route = respx.post("https://ntfy.sh/").mock(return_value=httpx.Response(403))
    with pytest.raises(httpx.HTTPStatusError):
        await NtfyNotifier("https://ntfy.sh", "t").send(MSG)
    assert route.call_count == 1


def test_ntfy_requires_topic() -> None:
    with pytest.raises(NotifierConfigError):
        NtfyNotifier("https://ntfy.sh", "")


async def test_console_notifier_prints_everything() -> None:
    out = io.StringIO()
    await ConsoleNotifier(out).send(MSG)
    text = out.getvalue()
    assert "P5" in text
    assert "🚨 Nvidia : chute de 6 %" in text
    assert "https://example.com/b" in text


def test_build_notifiers_dry_run_is_console_only() -> None:
    notifiers = build_notifiers(Settings(ntfy_topic="t"), dry_run=True)
    assert [n.name for n in notifiers] == ["console"]


def test_build_notifiers_multiple_channels() -> None:
    s = Settings(ntfy_topic="t", notify=NotifyConfig(channels=["ntfy", "console", "ntfy"]))
    assert [n.name for n in build_notifiers(s)] == ["ntfy", "console"]


def test_build_notifiers_ntfy_without_topic_fails() -> None:
    with pytest.raises(NotifierConfigError):
        build_notifiers(Settings())


def test_alert_notification_format() -> None:
    from veille.notify import alert_notification
    from veille.store import PendingAlert

    alert = PendingAlert(
        event_id=7,
        company="nvidia",
        category="market",
        importance=5,
        title="NVDA en baisse de 11,0 %",
        summary_fr="Action Nvidia (NVDA) : -11,0 %. Pas un conseil d'investissement.",
        links=["https://finance.yahoo.com/quote/NVDA", "https://b", "https://c", "https://d"],
    )
    msg = alert_notification(alert)
    assert msg.title == "Nvidia · NVDA en baisse de 11,0 %"
    assert msg.priority == 5
    assert msg.tags == ["chart_with_downwards_trend", "rotating_light"]
    assert msg.click_url == "https://finance.yahoo.com/quote/NVDA"
    assert msg.links == alert.links[:3]  # 1 à 3 liens sources
    assert "Importance : 5/5" in msg.body
    assert alert.dedup_key == "instant:event:7"


@pytest.mark.parametrize(
    ("utc_hour", "quiet"),
    [(21, False), (22, True), (2, True), (5, True), (6, False), (12, False)],
)
def test_quiet_hours_span_midnight_in_paris(utc_hour: int, quiet: bool) -> None:
    # Décembre : Paris = UTC+1. 22 h UTC = 23 h à Paris (début), 6 h UTC = 7 h (fin).
    now = datetime(2026, 12, 7, utc_hour, tzinfo=UTC)
    assert in_quiet_hours(now, NotifyConfig()) is quiet


def test_quiet_hours_can_be_disabled() -> None:
    cfg = NotifyConfig(quiet_hours_start=0, quiet_hours_end=0)
    assert not in_quiet_hours(datetime(2026, 12, 7, 2, tzinfo=UTC), cfg)


def _alert(**kw: object) -> PendingAlert:
    base: dict[str, object] = {
        "event_id": 1,
        "company": "openai",
        "category": "product",
        "importance": 5,
        "title": "Nouveau modèle",
        "summary_fr": "OpenAI annonce un modèle.",
        "links": ["https://openai.com/a", "https://x.com/b", "https://y.com/c", "https://z.com/d"],
    }
    return PendingAlert(**{**base, **kw})  # type: ignore[arg-type]


def test_alert_notification_from_llm_event() -> None:
    msg = alert_notification(_alert())
    assert msg.title == "OpenAI · Nouveau modèle"
    assert msg.priority == 5 and "rotating_light" in msg.tags
    assert msg.click_url == "https://openai.com/a" and len(msg.links) == 3
    assert msg.body.endswith("Importance : 5/5")


def test_alert_notification_marks_rumors() -> None:
    msg = alert_notification(_alert(importance=4, is_rumor=True))
    assert msg.body.endswith("Importance : 4/5 · non confirmé (rumeur)")
    assert "rotating_light" not in msg.tags
