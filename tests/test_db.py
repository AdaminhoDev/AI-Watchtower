from __future__ import annotations

from pathlib import Path

import psycopg
import pytest

from veille import db

pytestmark = pytest.mark.db

Conn = psycopg.Connection[tuple[object, ...]]


def test_discover_migrations_is_sorted_and_validated(tmp_path: Path) -> None:
    for name in ("010_b.sql", "002_a.sql"):
        (tmp_path / name).write_text("SELECT 1;", encoding="utf-8")
    assert [m.version for m in db.discover_migrations(tmp_path)] == ["002", "010"]

    (tmp_path / "pas-bon.sql").write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(ValueError, match="invalide"):
        db.discover_migrations(tmp_path)


def test_discover_migrations_rejects_duplicates(tmp_path: Path) -> None:
    (tmp_path / "001_a.sql").write_text("SELECT 1;", encoding="utf-8")
    (tmp_path / "001_b.sql").write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(ValueError, match="double"):
        db.discover_migrations(tmp_path)


def test_migrate_creates_schema_and_is_idempotent(db_conn: Conn) -> None:
    assert db.migrate(db_conn) == ["001", "002", "003", "004", "005", "006", "007", "008"]
    assert db.migrate(db_conn) == []

    tables = {
        str(r[0])
        for r in db_conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    }
    assert {"events", "articles", "price_snapshots", "notifications", "runs"} <= tables
    ext = db_conn.execute("SELECT 1 FROM pg_extension WHERE extname = 'vector'").fetchone()
    assert ext is not None


def test_failed_migration_is_rolled_back(db_conn: Conn, tmp_path: Path) -> None:
    (tmp_path / "001_ok.sql").write_text("CREATE TABLE t_ok (id int);", encoding="utf-8")
    (tmp_path / "002_ko.sql").write_text(
        "CREATE TABLE t_ko (id int); SELECT * FROM table_inexistante;", encoding="utf-8"
    )
    with pytest.raises(psycopg.errors.UndefinedTable):
        db.migrate(db_conn, tmp_path)
    db_conn.rollback()
    exists = db_conn.execute("SELECT to_regclass('t_ko'), to_regclass('t_ok')").fetchone()
    assert exists == (None, None)  # tout ou rien


def test_notifications_dedup_key_is_unique(db_conn: Conn) -> None:
    db.migrate(db_conn)
    insert = "INSERT INTO notifications (kind, dedup_key) VALUES ('instant', %s)"
    db_conn.execute(insert, ("instant:event:1",))
    with pytest.raises(psycopg.errors.UniqueViolation):
        db_conn.execute(insert, ("instant:event:1",))


def test_prune_only_clears_old_content(db_conn: Conn) -> None:
    db.migrate(db_conn)
    insert = """
        INSERT INTO articles (url, url_hash, title, content, source, source_type, fetched_at)
        VALUES (%s, %s, 't', 'texte', 's', 'press', now() - make_interval(days => %s))
    """
    db_conn.execute(insert, ("https://a", "h-old", 120))
    db_conn.execute(insert, ("https://b", "h-new", 10))
    db_conn.commit()

    assert db.prune_old_content(db_conn, 90) == 1
    rows = dict(db_conn.execute("SELECT url_hash, content FROM articles").fetchall())
    assert rows == {"h-old": None, "h-new": "texte"}
