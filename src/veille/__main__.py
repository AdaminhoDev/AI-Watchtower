"""Interface en ligne de commande : `veille …` (ou `python -m veille …`)."""

from __future__ import annotations

import asyncio
import io
import sys
from datetime import UTC, datetime

import httpx
import typer

from veille import db, digest, pipeline
from veille.embeddings import FastEmbedder
from veille.llm import LLM, LLMNotConfiguredError, build_llm
from veille.log import configure_logging, get_logger
from veille.notify import (
    Notification,
    Notifier,
    NotifierConfigError,
    build_admin_notifier,
    build_notifiers,
)
from veille.settings import Settings, get_settings

app = typer.Typer(help="Agent de veille : Nvidia, Anthropic, OpenAI.", no_args_is_help=True)
db_app = typer.Typer(help="Gestion de la base de données.", no_args_is_help=True)
app.add_typer(db_app, name="db")

log = get_logger("veille.cli")


@app.callback()
def _main() -> None:
    # Sous Windows, la console peut être en cp1252 : on force l'UTF-8 pour les emojis.
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    configure_logging()


@db_app.command("migrate")
def db_migrate() -> None:
    """Applique les migrations SQL manquantes."""
    settings = get_settings()
    with db.connect(settings.database_url) as conn:
        applied = db.migrate(conn)
    if applied:
        log.info("migrations appliquées", versions=applied)
    else:
        log.info("base déjà à jour")


@db_app.command("prune")
def db_prune() -> None:
    """Vide le texte des vieux articles pour rester dans le quota de la base."""
    settings = get_settings()
    days = settings.db.prune_content_after_days
    with db.connect(settings.database_url) as conn:
        count = db.prune_old_content(conn, days)
    log.info("contenu des vieux articles supprimé", articles=count, older_than_days=days)


@app.command("run")
def run(
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="N'envoie rien : affiche les alertes dans la console (la collecte est enregistrée).",
    ),
    bootstrap: bool | None = typer.Option(
        None,
        "--bootstrap/--no-bootstrap",
        help=(
            "Amorçage : enregistre et regroupe sans trier ni notifier. Par défaut, automatique "
            "si aucune exécution n'a encore abouti sur cette base."
        ),
    ),
) -> None:
    """Une exécution complète : collecte, règles, regroupement, tri LLM, alertes."""
    settings = get_settings()
    notifiers = _notifiers_or_exit(settings, dry_run)
    llm = _llm_or_none(settings)
    embedder = FastEmbedder(settings.dedup.model, settings.dedup.cache_dir)

    async def _run() -> None:
        timeout = httpx.Timeout(settings.collectors.timeout_s)
        with db.connect(settings.database_url, autocommit=True) as conn:
            async with httpx.AsyncClient(timeout=timeout) as client:
                await pipeline.run_once(
                    settings,
                    conn,
                    notifiers,
                    client=client,
                    embedder=embedder,
                    llm=llm,
                    now=datetime.now(UTC),
                    dry_run=dry_run,
                    bootstrap=bootstrap,
                    admin=build_admin_notifier(settings, dry_run=dry_run),
                )

    asyncio.run(_run())


@app.command("digest")
def digest_cmd(
    daily: bool = typer.Option(False, "--daily", help="Résumé quotidien (dernières 24 h)."),
    weekly: bool = typer.Option(False, "--weekly", help="Résumé hebdomadaire (7 derniers jours)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Afficher dans la console seulement."),
) -> None:
    """Envoie le résumé quotidien ou hebdomadaire (une fois par jour / par semaine)."""
    if daily == weekly:
        log.error("choisir exactement une option : --daily ou --weekly")
        raise typer.Exit(code=2)
    settings = get_settings()
    notifiers = _notifiers_or_exit(settings, dry_run)
    llm = _llm_or_none(settings)

    async def _run() -> digest.DigestResult:
        with db.connect(settings.database_url, autocommit=True) as conn:
            return await digest.run_digest(
                "daily" if daily else "weekly",
                conn,
                settings,
                notifiers,
                llm,
                now=datetime.now(UTC),
                dry_run=dry_run,
            )

    result = asyncio.run(_run())
    log.info(
        "résumé", kind=result.kind, events=result.events, sent=result.sent, skipped=result.skipped
    )


def _notifiers_or_exit(settings: Settings, dry_run: bool) -> list[Notifier]:
    try:
        return build_notifiers(settings, dry_run=dry_run)
    except NotifierConfigError as exc:
        log.error("configuration des notifications invalide", error=str(exc))
        raise typer.Exit(code=2) from exc


def _llm_or_none(settings: Settings) -> LLM | None:
    try:
        return build_llm(settings)
    except LLMNotConfiguredError as exc:
        log.warning("LLM non configuré : pas de tri ni de rédaction", error=str(exc))
        return None


@app.command("test-notify")
def test_notify(
    dry_run: bool = typer.Option(False, "--dry-run", help="Afficher dans la console seulement."),
) -> None:
    """Envoie une notification de test sur chaque canal activé."""
    settings = get_settings()
    try:
        notifiers = build_notifiers(settings, dry_run=dry_run)
    except NotifierConfigError as exc:
        log.error("configuration des notifications invalide", error=str(exc))
        raise typer.Exit(code=2) from exc

    if not notifiers:
        log.warning("aucun canal de notification activé (voir [notify].channels)")
        raise typer.Exit(code=1)

    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    msg = Notification(
        title="✅ AI Watchtower : notification de test",
        body=f"Si tu lis ceci, le canal fonctionne. Envoyé le {now}.",
        priority=3,
        tags=["white_check_mark"],
    )

    async def _send_all() -> int:
        failures = 0
        for notifier in notifiers:
            try:
                await notifier.send(msg)
                log.info("notification de test envoyée", channel=notifier.name)
            except Exception as exc:  # un canal en échec ne bloque pas les autres
                failures += 1
                log.error("échec de l'envoi", channel=notifier.name, error=repr(exc))
        return failures

    if asyncio.run(_send_all()):
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
