"""Surveillance de l'agent lui-même : un message à l'administrateur en cas d'anomalie.

Le topic `NTFY_ADMIN_TOPIC` est distinct de celui des utilisateurs et ne reçoit rien tant que
tout va bien. À la fin de chaque `veille run`, on regarde la table `runs` :
- **trop peu d'exécutions** : moins de `min_runs_24h` sur 24 h glissantes (le déclencheur
  externe ou le cron de secours a des ratés) ;
- **échecs répétés** : les `max_consecutive_failed_runs` dernières exécutions, celle-ci
  comprise, ont toutes des erreurs ou ne sont jamais allées au bout.

Au plus un message par anomalie et par jour (clé `admin:<anomalie>:<date>`).

Limite : si plus aucune exécution n'a lieu, ce contrôle ne tourne pas non plus. C'est alors
l'absence du résumé quotidien (ou du message « Journée calme ») qui donne l'alerte, et GitHub
prévient déjà par e-mail quand un workflow échoue.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from veille.log import get_logger
from veille.notify import Notification, Notifier, NotSentError
from veille.settings import AdminConfig
from veille.store import Conn, claim_notification

log = get_logger("veille.health")

AnomalyKind = Literal["few_runs", "repeated_failures"]
ERROR_CHARS = 300


@dataclass(frozen=True)
class RunSummary:
    started_at: datetime
    finished: bool
    errors: tuple[str, ...] = ()

    @property
    def failed(self) -> bool:
        return not self.finished or bool(self.errors)


@dataclass(frozen=True)
class Anomaly:
    kind: AnomalyKind
    message: str


def detect_anomalies(
    *,
    runs_24h: int,
    first_run_at: datetime | None,
    recent: Sequence[RunSummary],
    now: datetime,
    cfg: AdminConfig,
) -> list[Anomaly]:
    """Fonction pure. `recent` : dernières exécutions, la plus récente d'abord.

    Pas d'alerte « trop peu d'exécutions » tant que l'historique ne couvre pas 24 h
    (premier jour après le déploiement).
    """
    found: list[Anomaly] = []
    if (
        first_run_at is not None
        and first_run_at <= now - timedelta(hours=24)
        and runs_24h < cfg.min_runs_24h
    ):
        found.append(
            Anomaly(
                "few_runs",
                f"Seulement {runs_24h} exécutions en 24 h (minimum attendu : "
                f"{cfg.min_runs_24h}). Vérifier cron-job.org et le jeton GitHub.",
            )
        )
    n = cfg.max_consecutive_failed_runs
    last = recent[:n]
    if len(last) >= n and all(r.failed for r in last):
        detail = next(
            (r.errors[-1] for r in last if r.errors), "exécution interrompue, jamais terminée"
        )
        if len(detail) > ERROR_CHARS:
            detail = detail[: ERROR_CHARS - 1] + "…"
        found.append(
            Anomaly(
                "repeated_failures",
                f"{n} exécutions en échec d'affilée. Dernière erreur : {detail}",
            )
        )
    return found


def _errors(value: object) -> tuple[str, ...]:
    return tuple(str(e) for e in value) if isinstance(value, list) else ()


def load_history(
    conn: Conn, *, current: RunSummary, current_run_id: int, now: datetime, cfg: AdminConfig
) -> tuple[int, datetime | None, list[RunSummary]]:
    """Nombre d'exécutions sur 24 h, date de la première, et dernières exécutions (la plus
    récente d'abord), l'exécution en cours comprise (ses stats ne sont pas encore écrites)."""
    row = conn.execute(
        "SELECT count(*) FILTER (WHERE started_at > %s AND id <> %s), min(started_at) FROM runs",
        (now - timedelta(hours=24), current_run_id),
    ).fetchone()
    assert row is not None
    runs_24h = int(str(row[0])) + 1
    first = row[1] if isinstance(row[1], datetime) else current.started_at
    # Une exécution non terminée mais récente tourne peut-être encore : on l'ignore.
    rows = conn.execute(
        """
        SELECT started_at, finished_at IS NOT NULL, stats->'errors' FROM runs
        WHERE id <> %s AND (finished_at IS NOT NULL OR started_at < %s)
        ORDER BY started_at DESC
        LIMIT %s
        """,
        (
            current_run_id,
            now - timedelta(minutes=cfg.unfinished_after_minutes),
            max(0, cfg.max_consecutive_failed_runs - 1),
        ),
    ).fetchall()
    recent = [current] + [
        RunSummary(started_at=r[0], finished=bool(r[1]), errors=_errors(r[2]))
        for r in rows
        if isinstance(r[0], datetime)
    ]
    return runs_24h, first, recent


def admin_key(anomaly: Anomaly, now: datetime, timezone: str) -> str:
    return f"admin:{anomaly.kind}:{now.astimezone(ZoneInfo(timezone)).date().isoformat()}"


async def check_health(
    conn: Conn,
    admin: Notifier,
    *,
    current: RunSummary,
    current_run_id: int,
    now: datetime,
    cfg: AdminConfig,
    timezone: str,
) -> list[str]:
    """Prévient l'administrateur des anomalies. Renvoie les clés des messages envoyés."""
    runs_24h, first, recent = load_history(
        conn, current=current, current_run_id=current_run_id, now=now, cfg=cfg
    )
    sent: list[str] = []
    for anomaly in detect_anomalies(
        runs_24h=runs_24h, first_run_at=first, recent=recent, now=now, cfg=cfg
    ):
        key = admin_key(anomaly, now, timezone)
        msg = Notification(
            title="Veille : anomalie", body=anomaly.message, priority=4, tags=["warning"]
        )
        try:
            with conn.transaction():
                if not claim_notification(
                    conn, kind="admin", event_id=None, dedup_key=key, sent_at=now
                ):
                    continue  # déjà signalée aujourd'hui
                try:
                    await admin.send(msg)
                except Exception as exc:  # annule la réservation : on réessaiera
                    raise NotSentError from exc
        except NotSentError as exc:
            log.error("message administrateur non envoyé", key=key, error=repr(exc.__cause__))
            continue
        log.warning("anomalie signalée à l'administrateur", key=key, message=anomaly.message)
        sent.append(key)
    return sent
