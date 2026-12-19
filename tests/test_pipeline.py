"""Pipeline complet sur une vraie base Postgres, toutes les sources simulées (respx).

Critère de fin de la phase 1 : deux exécutions consécutives n'envoient aucun doublon.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import psycopg
import pytest
import respx
from psycopg.types.json import Jsonb

from tests.conftest import fixture_bytes
from tests.fakes import FakeChat, FakeEmbedder, triage_json
from veille import pipeline
from veille.llm import LLM
from veille.notify import Notification
from veille.settings import (
    AlertsConfig,
    CollectorsConfig,
    CompanyConfig,
    EdgarConfig,
    EdgarNameWatch,
    PricesConfig,
    RssFeedConfig,
    RulesConfig,
    Settings,
    TickerConfig,
)

pytestmark = pytest.mark.db

Conn = psycopg.Connection[tuple[object, ...]]

# Lundi 7 décembre 2026, 11 h 20 à New York : marché ouvert. Même instant que le cours
# Finnhub de la fixture (NVDA à -6,2 %).
NOW = datetime(2026, 12, 7, 16, 20, tzinfo=UTC)


class Recorder:
    """Canal de notification de test : garde ce qu'il reçoit, ou échoue à la demande."""

    name = "recorder"

    def __init__(self, fail: bool = False) -> None:
        self.sent: list[Notification] = []
        self.fail = fail

    async def send(self, msg: Notification) -> None:
        if self.fail:
            raise RuntimeError("canal en panne")
        self.sent.append(msg)


def _settings() -> Settings:
    return Settings(
        http_user_agent="ai-watchtower-test/0.1 (contact: test@example.com)",
        finnhub_api_key="fh_key",
        companies={"openai": CompanyConfig(keywords=["openai"])},
        collectors=CollectorsConfig(
            lookback_hours=24 * 30,  # les fixtures enregistrées datent de fin novembre
            rss=[
                RssFeedConfig(
                    name="openai-news", url="https://openai.com/news/rss.xml", company="openai"
                ),
                RssFeedConfig(
                    name="openai-status",
                    url="https://status.openai.com/history.rss",
                    company="openai",
                    source_type="status",
                ),
                RssFeedConfig(name="en-panne", url="https://broken.example/feed"),
            ],
            edgar=EdgarConfig(
                tickers={"NVDA": "nvidia"},
                forms=["8-K", "4"],
                name_watch=[EdgarNameWatch(name="OpenAI", company="openai")],
            ),
            prices=PricesConfig(tickers={"NVDA": TickerConfig(company="nvidia", threshold_pct=5)}),
        ),
        rules=RulesConfig(
            filing_importance={"8-K": 4, "S-1": 5},
            status_major_keywords=["full outage"],
        ),
        alerts=AlertsConfig(window_hours=24 * 30),
    )


def _mock_sources(status_text: str = "Degraded performance") -> None:
    for origin in ("https://openai.com", "https://status.openai.com", "https://broken.example"):
        respx.get(f"{origin}/robots.txt").mock(return_value=httpx.Response(404))
    respx.get("https://openai.com/news/rss.xml").mock(
        return_value=httpx.Response(200, content=fixture_bytes("rss_openai_news.xml"))
    )
    # Premier incident du flux : on change l'état du composant (description et contenu).
    status = fixture_bytes("status_openai.rss").replace(
        b"<li>Conversations (Operational)</li>",
        f"<li>Conversations ({status_text})</li>".encode(),
        2,
    )
    respx.get("https://status.openai.com/history.rss").mock(
        return_value=httpx.Response(200, content=status)
    )
    respx.get("https://broken.example/feed").mock(return_value=httpx.Response(404))
    respx.get("https://www.sec.gov/files/company_tickers.json").mock(
        return_value=httpx.Response(200, content=fixture_bytes("sec_company_tickers.json"))
    )
    respx.get("https://data.sec.gov/submissions/CIK0001045810.json").mock(
        return_value=httpx.Response(200, content=fixture_bytes("sec_submissions_nvda.json"))
    )
    respx.get("https://www.sec.gov/cgi-bin/browse-edgar").mock(
        return_value=httpx.Response(
            200, content=fixture_bytes("edgar_current_openai_SYNTHETIQUE.atom")
        )
    )
    respx.get("https://finnhub.io/api/v1/quote").mock(
        return_value=httpx.Response(
            200, content=fixture_bytes("finnhub_quote_nvda_SYNTHETIQUE.json")
        )
    )


async def _run(
    conn: Conn, notifiers: list[Recorder], *, dry_run: bool = False
) -> pipeline.RunStats:
    async with httpx.AsyncClient() as client:
        return await pipeline.run_once(
            _settings(),
            conn,
            list(notifiers),
            client=client,
            embedder=None,
            llm=None,
            now=NOW,
            digests=False,
            dry_run=dry_run,
            bootstrap=False,
        )


def _count(conn: Conn, sql: str) -> int:
    row = conn.execute(sql).fetchone()
    assert row is not None
    return int(str(row[0]))


@respx.mock
async def test_two_consecutive_runs_send_no_duplicate(conn: Conn) -> None:
    _mock_sources()
    recorder = Recorder()

    first = await _run(conn, [recorder])
    titles = sorted(n.title for n in recorder.sent)
    # Les trois 8-K de Nvidia du mois, le S-1 (synthétique) d'OpenAI, la chute de NVDA.
    # Les formulaires 4 sont collectés mais ne déclenchent aucune règle.
    assert titles == [
        "Nvidia · Dépôt SEC 8-K : changement de dirigeant ou d'administrateur",
        "Nvidia · Dépôt SEC 8-K : changement de dirigeant ou d'administrateur",
        "Nvidia · Dépôt SEC 8-K : résultats financiers",
        "Nvidia · NVDA en baisse de 6,2 %",
        "OpenAI · Dépôt SEC S-1",
    ]
    assert first.alerts_sent == 5
    assert first.rule_events == {"filing": 4, "price": 1}
    assert first.errors and "en-panne" in first.errors[0]  # collecteur en échec, pas fatal
    s1 = next(n for n in recorder.sent if "S-1" in n.title)
    assert s1.priority == 5 and s1.click_url and s1.click_url.startswith("https://www.sec.gov/")

    second = await _run(conn, [recorder])
    assert len(recorder.sent) == 5  # rien de nouveau
    assert second.alerts_sent == 0 and second.articles_new == 0 and not second.rule_events

    assert _count(conn, "SELECT count(*) FROM notifications") == 5
    assert _count(conn, "SELECT count(*) FROM events") == 5
    assert _count(conn, "SELECT count(*) FROM runs WHERE finished_at IS NOT NULL") == 2
    assert _count(conn, "SELECT count(DISTINCT ts) FROM price_snapshots") == 1
    stats = conn.execute("SELECT stats FROM runs ORDER BY id LIMIT 1").fetchone()
    assert stats is not None and isinstance(stats[0], dict)
    assert stats[0]["items_by_collector"]["rss:openai-news"] == 6


@respx.mock
async def test_dry_run_prints_but_does_not_mark_as_sent(conn: Conn) -> None:
    _mock_sources()
    console = Recorder()
    await _run(conn, [console], dry_run=True)
    assert len(console.sent) == 5
    assert _count(conn, "SELECT count(*) FROM notifications") == 0

    real = Recorder()
    await _run(conn, [real])  # la vraie exécution suivante envoie bien les alertes
    assert len(real.sent) == 5

    # La table runs dit si une exécution était un test ou une vraie (diagnostic sans terminal).
    rows = conn.execute("SELECT stats->>'dry_run' FROM runs ORDER BY id").fetchall()
    assert [r[0] for r in rows] == ["true", "false"]


@respx.mock
async def test_failed_send_is_retried_next_run(conn: Conn) -> None:
    _mock_sources()
    down = Recorder(fail=True)
    stats = await _run(conn, [down])
    assert stats.alerts_failed == 5 and stats.alerts_sent == 0
    assert _count(conn, "SELECT count(*) FROM notifications") == 0

    up = Recorder()
    assert (await _run(conn, [up])).alerts_sent == 5


@respx.mock
async def test_one_working_channel_is_enough(conn: Conn) -> None:
    _mock_sources()
    ok = Recorder()
    stats = await _run(conn, [Recorder(fail=True), ok])
    assert stats.alerts_sent == 5 and len(ok.sent) == 5
    await _run(conn, [ok])
    assert len(ok.sent) == 5  # pas de renvoi sur le canal qui avait marché


@respx.mock
async def test_incident_escalating_to_full_outage_alerts_once(conn: Conn) -> None:
    """Même URL d'incident : d'abord dégradé, puis panne totale → une alerte, au 2e passage."""
    _mock_sources("Degraded performance")
    recorder = Recorder()
    await _run(conn, [recorder])
    assert not any("Panne majeure" in n.title for n in recorder.sent)

    respx.clear()
    _mock_sources("Full outage")
    await _run(conn, [recorder])
    await _run(conn, [recorder])
    outages = [n for n in recorder.sent if "Panne majeure" in n.title]
    assert len(outages) == 1 and outages[0].priority == 5
    assert outages[0].click_url == (
        "https://status.openai.com/incidents/01M9771AXPCZWVY3RR7NRE11N6"
    )


@respx.mock
async def test_without_finnhub_key_prices_are_skipped_not_fatal(conn: Conn) -> None:
    _mock_sources()
    settings = _settings().model_copy(update={"finnhub_api_key": None})
    recorder = Recorder()
    async with httpx.AsyncClient() as client:
        stats = await pipeline.run_once(
            settings, conn, [recorder], client=client, embedder=None, llm=None, now=NOW,
            bootstrap=False, digests=False,
        )  # fmt: skip
    assert any("FINNHUB_API_KEY" in e for e in stats.errors)
    assert len(recorder.sent) == 4  # les 8-K et le S-1 partent quand même
    assert json.dumps(stats.as_dict())  # les stats restent sérialisables


@respx.mock
async def test_repeated_failures_are_reported_to_the_admin(conn: Conn) -> None:
    for hours in (2, 1):  # deux exécutions précédentes en erreur
        conn.execute(
            "INSERT INTO runs (started_at, finished_at, stats) VALUES (%s, %s, %s)",
            (NOW - timedelta(hours=hours), NOW - timedelta(hours=hours) + timedelta(minutes=2),
             Jsonb({"errors": ["prices: FINNHUB_API_KEY manquant"]})),
        )  # fmt: skip
    _mock_sources()
    settings = _settings().model_copy(update={"finnhub_api_key": None})
    admin = Recorder()
    async with httpx.AsyncClient() as client:
        stats = await pipeline.run_once(
            settings, conn, [Recorder()], client=client, embedder=None, llm=None, now=NOW,
            bootstrap=False, digests=False, admin=admin,
        )  # fmt: skip
    assert [k.split(":")[1] for k in stats.admin_alerts] == ["repeated_failures"]
    (msg,) = admin.sent
    assert msg.body.startswith("3 exécutions en échec d'affilée. Dernière erreur : ")


# --- Phase 2 : amorçage, regroupement, tri LLM, heures calmes ------------------------------


async def _run_full(
    conn: Conn,
    notifiers: list[Recorder],
    chat: FakeChat,
    *,
    now: datetime = NOW,
    bootstrap: bool | None = None,
) -> tuple[pipeline.RunStats, LLM]:
    settings = _settings().model_copy(update={"llm_model_triage": "triage-model"})
    llm = LLM(chat)
    async with httpx.AsyncClient() as client:
        stats = await pipeline.run_once(
            settings,
            conn,
            list(notifiers),
            client=client,
            embedder=FakeEmbedder(),
            llm=llm,
            now=now,
            digests=False,
            bootstrap=bootstrap,
        )
    return stats, llm


@respx.mock
async def test_first_run_is_a_silent_bootstrap(conn: Conn) -> None:
    """Base vide : la 1re exécution enregistre et regroupe tout, sans LLM ni alerte. Ensuite
    seul ce qui est vraiment nouveau part (ici, l'incident qui devient une panne totale), et
    le cours, qui n'est pas un historique."""
    _mock_sources()
    recorder = Recorder()
    stats, llm = await _run_full(conn, [recorder], FakeChat())  # tout appel LLM échouerait
    assert stats.bootstrap and stats.events_created > 0 and stats.rule_events
    assert recorder.sent == [] and llm.calls == 0
    assert _count(conn, "SELECT count(*) FROM events WHERE NOT bootstrap") == 1  # le cours

    stats, llm = await _run_full(conn, [recorder], FakeChat())
    assert not stats.bootstrap  # une exécution a abouti : l'amorçage est fini
    # Seul le cours, actuel par nature, n'est pas tu par l'amorçage.
    assert [n.title for n in recorder.sent] == ["Nvidia · NVDA en baisse de 6,2 %"]
    assert llm.calls == 0

    respx.clear()
    _mock_sources("Full outage")
    await _run_full(conn, [recorder], FakeChat())
    assert [n.title for n in recorder.sent][1:] == [
        "OpenAI · Panne majeure : " + _incident_title(conn)
    ]


def _incident_title(conn: Conn) -> str:
    row = conn.execute(
        "SELECT title FROM articles WHERE url LIKE 'https://status.openai.com/incidents/%%' "
        "ORDER BY id LIMIT 1"
    ).fetchone()
    assert row is not None
    return str(row[0])


@respx.mock
async def test_llm_importance_5_events_alert_once(conn: Conn) -> None:
    _mock_sources()
    recorder = Recorder()
    stats, llm = await _run_full(conn, [recorder], FakeChat(triage_json(5)), bootstrap=False)

    assert stats.events_created > 0 and stats.triaged == stats.events_created
    assert llm.calls == stats.triaged  # un appel par événement, pas par article
    llm_alerts = [n for n in recorder.sent if n.body.startswith("Résumé de test.")]
    assert len(llm_alerts) == stats.triaged
    assert all(n.body.endswith("Importance : 5/5") and n.click_url for n in llm_alerts)
    assert stats.alerts_sent == 5 + stats.triaged  # + les alertes de règles

    again, llm = await _run_full(conn, [recorder], FakeChat())
    assert again.alerts_sent == 0 and llm.calls == 0


@respx.mock
async def test_llm_importance_4_is_kept_for_the_digest(conn: Conn) -> None:
    _mock_sources()
    recorder = Recorder()
    # Importance 3 + 1 (source officielle) = 4 : sous le seuil d'alerte LLM (5).
    stats, _ = await _run_full(conn, [recorder], FakeChat(triage_json(3)), bootstrap=False)
    assert stats.triaged > 0 and stats.alerts_sent == 5  # les règles seulement
    assert _count(conn, "SELECT count(*) FROM events WHERE triggered_by = 'llm'") == stats.triaged


@respx.mock
async def test_quiet_hours_defer_all_but_importance_5(conn: Conn) -> None:
    _mock_sources()
    recorder = Recorder()
    night = datetime(2026, 12, 7, 22, 30, tzinfo=UTC)  # 23 h 30 à Paris
    stats, _ = await _run_full(
        conn, [recorder], FakeChat(triage_json(2)), now=night, bootstrap=False
    )
    assert [n.title for n in recorder.sent] == ["OpenAI · Dépôt SEC S-1"]
    assert stats.alerts_deferred == 4  # 3 dépôts 8-K + la clôture de NVDA (importance 4)

    morning = datetime(2026, 12, 8, 6, 30, tzinfo=UTC)  # 7 h 30 à Paris
    stats, _ = await _run_full(conn, [recorder], FakeChat(triage_json(2)), now=morning)
    assert stats.alerts_sent == 4 and stats.alerts_deferred == 0
    assert "Nvidia · NVDA a clôturé en baisse de 6,2 %" in [n.title for n in recorder.sent]


@respx.mock
async def test_ant_stale_finnhub_prev_close_is_corrected_by_our_friday_close(conn: Conn) -> None:
    """Cas réel du 7/12 : Finnhub donne pour ANT `pc` = 83 $ (prix d'introduction) alors que
    la clôture de vendredi, enregistrée par une exécution précédente, est à 126 $. L'alerte
    doit être une baisse de 8,4 %, pas une hausse de 39 %."""
    settings = Settings(
        finnhub_api_key="fh_key",
        collectors=CollectorsConfig(
            prices=PricesConfig(tickers={"ANT": TickerConfig(company="anthropic", threshold_pct=8)})
        ),
        alerts=AlertsConfig(window_hours=24 * 30),
    )
    quotes = iter(
        [  # vendredi 4/12 16 h, puis lundi 7/12 9 h 32 (New York)
            {"c": 126.0, "pc": 121.04, "t": 1796418000},
            {"c": 115.38, "pc": 83, "t": 1796653973},
        ]
    )
    respx.get("https://finnhub.io/api/v1/quote").mock(
        side_effect=lambda _request: httpx.Response(200, json=next(quotes))
    )
    recorder = Recorder()

    async def run(now: datetime) -> None:
        async with httpx.AsyncClient() as client:
            await pipeline.run_once(
                settings, conn, [recorder], client=client, embedder=None, llm=None, now=now,
                bootstrap=False, digests=False,
            )  # fmt: skip

    await run(datetime(2026, 12, 4, 21, 5, tzinfo=UTC))  # +4,1 % vendredi : rien
    assert recorder.sent == []
    await run(datetime(2026, 12, 7, 14, 33, tzinfo=UTC))
    assert [n.title for n in recorder.sent] == ["Anthropic · ANT en baisse de 8,4 %"]
    assert _count(conn, "SELECT count(*) FROM events WHERE rule_key LIKE 'price:ANT:up:%'") == 0


@respx.mock
async def test_digests_run_after_alerts_but_never_in_dry_run(conn: Conn) -> None:
    _mock_sources()

    async def run(dry_run: bool) -> pipeline.RunStats:
        async with httpx.AsyncClient() as client:
            return await pipeline.run_once(
                _settings(), conn, [Recorder()], client=client, embedder=None, llm=None,
                now=NOW, dry_run=dry_run, bootstrap=False,
            )  # fmt: skip

    dry = await run(dry_run=True)
    assert dry.digests == {}
    assert _count(conn, "SELECT count(*) FROM notifications WHERE kind <> 'instant'") == 0

    real = await run(dry_run=False)  # lundi 17 h 20 à Paris : quotidien et rattrapage de l'hebdo
    assert real.digests["daily"]["key"] == "daily:2026-12-07"
    assert real.digests["weekly"]["key"] == "weekly:2026-W49"
    row = conn.execute("SELECT stats->'digests' FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None and set(row[0]) == {"daily", "weekly"}
