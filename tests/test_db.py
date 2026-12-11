import pytest

pytestmark = pytest.mark.db


def test_migrations_are_recorded(conn):
    rows = conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
    assert rows, "at least one migration must be recorded"
    assert rows[0][0] == 1


def test_migrate_twice_changes_nothing(dburl, conn):
    from orderproof.db import migrate

    before = conn.execute("SELECT count(*) FROM schema_migrations").fetchone()[0]
    applied = migrate(dburl)
    after = conn.execute("SELECT count(*) FROM schema_migrations").fetchone()[0]
    assert applied == []
    assert before == after
