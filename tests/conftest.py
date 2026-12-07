from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest

from veille import db, store
from veille.settings import get_settings

_ENV_PREFIXES = (
    "NTFY_", "DATABASE_URL", "VEILLE_", "HTTP_USER_AGENT", "FINNHUB_", "GITHUB_TOKEN",
    "LLM_", "MAX_LLM_CALLS_PER_RUN",
)  # fmt: skip
FIXTURES = Path(__file__).resolve().parent / "fixtures"


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Chaque test part d'une config vide : ni le .env ni le config.toml du dépôt."""
    for key in list(os.environ):
        if key.startswith(_ENV_PREFIXES):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)  # pas de .env ni de config.toml dans ce dossier
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def db_conn() -> Iterator[psycopg.Connection[tuple[object, ...]]]:
    """Base de test vierge (schéma public recréé). Exige TEST_DATABASE_URL."""
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL non défini")
    with psycopg.connect(url, autocommit=True, connect_timeout=10) as admin:
        admin.execute("DROP SCHEMA IF EXISTS public CASCADE")
        admin.execute("CREATE SCHEMA public")
    with psycopg.connect(url, connect_timeout=10) as conn:
        yield conn


@pytest.fixture
def conn(db_conn: psycopg.Connection[tuple[object, ...]]) -> Iterator[store.Conn]:
    """Base vierge et migrée, connexion en autocommit comme en production."""
    db.migrate(db_conn)
    db_conn.commit()
    with db.connect(os.environ["TEST_DATABASE_URL"], autocommit=True) as c:
        yield c
