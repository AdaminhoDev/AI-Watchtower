"""Accès à Postgres : connexion, migrations SQL numérotées, maintenance.

Pas d'ORM : des requêtes SQL explicites avec psycopg 3.
Les migrations sont les fichiers `migrations/NNN_nom.sql`, appliqués dans l'ordre,
chacun dans sa propre transaction, et notés dans la table `schema_migrations`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import psycopg

DEFAULT_MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"
_MIGRATION_RE = re.compile(r"^(\d{3,})_[\w-]+\.sql$")


@dataclass(frozen=True)
class Migration:
    version: str
    path: Path


CONNECT_TIMEOUT_S = 10  # une base injoignable doit faire échouer vite, pas bloquer en silence


def connect(
    database_url: str, *, autocommit: bool = False
) -> psycopg.Connection[tuple[object, ...]]:
    return psycopg.connect(database_url, connect_timeout=CONNECT_TIMEOUT_S, autocommit=autocommit)


def discover_migrations(directory: Path = DEFAULT_MIGRATIONS_DIR) -> list[Migration]:
    """Liste les fichiers de migration, triés par numéro. Refuse les numéros en double."""
    found: dict[str, Migration] = {}
    for path in sorted(directory.glob("*.sql")):
        match = _MIGRATION_RE.match(path.name)
        if match is None:
            raise ValueError(f"Nom de migration invalide : {path.name} (attendu : 001_nom.sql)")
        version = match.group(1)
        if version in found:
            raise ValueError(f"Numéro de migration en double : {version}")
        found[version] = Migration(version=version, path=path)
    return [found[v] for v in sorted(found, key=int)]


def migrate(
    conn: psycopg.Connection[tuple[object, ...]],
    directory: Path = DEFAULT_MIGRATIONS_DIR,
) -> list[str]:
    """Applique les migrations manquantes. Renvoie les versions appliquées (idempotent)."""
    with conn.transaction():
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
              version    TEXT PRIMARY KEY,
              applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        # Verrou applicatif : deux `migrate` lancés en même temps ne se marchent pas dessus.
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('veille_migrate'))")
        applied = {str(row[0]) for row in conn.execute("SELECT version FROM schema_migrations")}

        newly_applied: list[str] = []
        for migration in discover_migrations(directory):
            if migration.version in applied:
                continue
            sql = migration.path.read_text(encoding="utf-8")
            with conn.transaction():  # savepoint : une migration = tout ou rien
                conn.execute(sql.encode("utf-8"))
                conn.execute(
                    "INSERT INTO schema_migrations (version) VALUES (%s)", (migration.version,)
                )
            newly_applied.append(migration.version)
    return newly_applied


def prune_old_content(conn: psycopg.Connection[tuple[object, ...]], older_than_days: int) -> int:
    """Vide `content` des vieux articles (on garde titre, URL, embedding). Renvoie le nombre."""
    with conn.transaction():
        cur = conn.execute(
            """
            UPDATE articles SET content = NULL
            WHERE content IS NOT NULL
              AND fetched_at < now() - make_interval(days => %s)
            """,
            (older_than_days,),
        )
        return cur.rowcount
