"""Surveillance : messages à l'administrateur (trop peu d'exécutions, échecs répétés)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from psycopg.types.json import Jsonb

from veille import store
from veille.health import RunSummary, check_health, detect_anomalies
from veille.notify import Notification, build_admin_notifier
from veille.settings import AdminConfig, Settings

NOW = datetime(2026, 12, 20, 9, 2, tzinfo=UTC)
CFG = AdminConfig()  # 36 exécutions en 24 h, 3 échecs d'affilée
OLD = NOW - timedelta(days=10)  # historique de plus de 24 h


def _ok(minutes_ago: int = 0) -> RunSummary:
    return RunSummary(started_at=NOW - timedelta(minutes=minutes_ago), finished=True)


def _ko(error: str | None = "collect:rss: timeout", minutes_ago: int = 0) -> RunSummary:
    started = NOW - timedelta(minutes=minutes_ago)
    if error is None:  # interrompue : jamais terminée
        return RunSummary(started_at=started, finished=False)
    return RunSummary(started_at=started, finished=True, errors=(error,))


def _kinds(**kw: object) -> list[str]:
    args: dict[str, object] = {"runs_24h": 48, "first_run_at": OLD, "recent": [_ok()]}
    args.update(kw)
    return [a.kind for a in detect_anomalies(now=NOW, cfg=CFG, **args)]  # type: ignore[arg-type]


# --- Détection (fonction pure) ----------------------------------------------------------


def test_nothing_to_report_on_a_normal_day() -> None:
    assert _kinds() == []


def test_too_few_runs_in_24h() -> None:
    assert _kinds(runs_24h=35) == ["few_runs"]
    assert _kinds(runs_24h=36) == []


def test_no_few_runs_alert_before_24h_of_history() -> None:
    assert _kinds(runs_24h=3, first_run_at=NOW - timedelta(hours=5)) == []


def test_repeated_failures() -> None:
    assert _kinds(recent=[_ko(), _ko(), _ko()]) == ["repeated_failures"]
    assert _kinds(recent=[_ko(), _ok(), _ko()]) == []  # une réussite au milieu
    assert _kinds(recent=[_ko(), _ko()]) == []  # pas encore 3 exécutions


def test_failure_message_quotes_the_latest_error() -> None:
    recent = [_ko(None), _ko("triage: 429 Too Many Requests"), _ko("dedup: modèle absent")]
    (anomaly,) = detect_anomalies(runs_24h=48, first_run_at=OLD, recent=recent, now=NOW, cfg=CFG)
    assert anomaly.message.startswith("3 exécutions en échec d'affilée.")
    assert anomaly.message.endswith("triage: 429 Too Many Requests")


def test_interrupted_runs_count_as_failures() -> None:
    (anomaly,) = detect_anomalies(
        runs_24h=48, first_run_at=OLD, recent=[_ko(None)] * 3, now=NOW, cfg=CFG
    )
    assert "interrompue" in anomaly.message


def test_admin_notifier_only_with_a_topic() -> None:
    assert build_admin_notifier(Settings()) is None
    assert build_admin_notifier(Settings(ntfy_admin_topic="admin-xyz"), dry_run=True) is None
    assert build_admin_notifier(Settings(ntfy_admin_topic="admin-xyz")) is not None


# --- Avec la base -----------------------------------------------------------------------


class Recorder:
    name = "recorder"

    def __init__(self) -> None:
        self.sent: list[Notification] = []

    async def send(self, msg: Notification) -> None:
        self.sent.append(msg)


def _run(
    conn: store.Conn, started: datetime, *, finished: bool = True, errors: list[str] | None = None
) -> int:
    row = conn.execute(
        "INSERT INTO runs (started_at, finished_at, stats) VALUES (%s, %s, %s) RETURNING id",
        (started, started + timedelta(minutes=2) if finished else None,
         Jsonb({"errors": errors or []})),
    ).fetchone()  # fmt: skip
    assert row is not None
    return int(str(row[0]))


async def _check(
    conn: store.Conn, admin: Recorder, now: datetime, errors: tuple[str, ...] = ()
) -> list[str]:
    run_id = _run(conn, now, finished=False)  # l'exécution en cours
    return await check_health(
        conn,
        admin,
        current=RunSummary(started_at=now, finished=True, errors=errors),
        current_run_id=run_id,
        now=now,
        cfg=CFG,
        timezone="Europe/Paris",
    )


@pytest.mark.db
async def test_few_runs_alert_is_sent_once_a_day(conn: store.Conn) -> None:
    _run(conn, NOW - timedelta(days=3))
    for hours in (1, 5, 9):
        _run(conn, NOW - timedelta(hours=hours))
    admin = Recorder()

    assert await _check(conn, admin, NOW) == ["admin:few_runs:2026-12-20"]
    (msg,) = admin.sent
    assert msg.title == "Veille : anomalie" and msg.priority == 4
    assert msg.body.startswith("Seulement 4 exécutions en 24 h")  # 3 + celle-ci

    assert await _check(conn, admin, NOW + timedelta(minutes=30)) == []  # déjà signalée
    assert len(admin.sent) == 1


@pytest.mark.db
async def test_repeated_failures_alert(conn: store.Conn) -> None:
    for i in range(48):  # assez d'exécutions : seule la série d'échecs compte
        _run(conn, NOW - timedelta(minutes=30 * (i + 3)))
    _run(conn, NOW - timedelta(minutes=60), errors=["collect:rss: timeout"])
    _run(conn, NOW - timedelta(minutes=30), finished=False)  # interrompue
    admin = Recorder()
    sent = await _check(conn, admin, NOW, errors=("triage: 429",))
    assert sent == ["admin:repeated_failures:2026-12-20"]
    assert admin.sent[0].body.endswith("triage: 429")


@pytest.mark.db
async def test_a_run_that_may_still_be_running_is_not_a_failure(conn: store.Conn) -> None:
    for i in range(48):
        _run(conn, NOW - timedelta(minutes=30 * (i + 3)))
    _run(conn, NOW - timedelta(minutes=60), errors=["x"])
    _run(conn, NOW - timedelta(minutes=5), finished=False)  # récente : peut-être en cours
    admin = Recorder()
    assert await _check(conn, admin, NOW, errors=("y",)) == []  # la 3e en arrière a réussi


@pytest.mark.db
async def test_a_failing_admin_channel_is_retried(conn: store.Conn) -> None:
    class Down(Recorder):
        async def send(self, msg: Notification) -> None:
            raise RuntimeError("ntfy injoignable")

    _run(conn, NOW - timedelta(days=3))
    assert await _check(conn, Down(), NOW) == []
    admin = Recorder()
    assert await _check(conn, admin, NOW + timedelta(minutes=30)) == ["admin:few_runs:2026-12-20"]
