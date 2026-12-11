"""Tiny migration runner: numbered .sql files in orderproof/migrations, applied once each, in order.

Why not Alembic: there are only a handful of hand-written SQL files and I want every statement visible
in review. Each file runs in its own transaction together with its row in schema_migrations, so a
failed migration leaves nothing half-applied.
"""

from __future__ import annotations

import re
from importlib import resources

import psycopg

_NAME = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")


def _migration_files() -> list[tuple[int, str, str]]:
    out = []
    for entry in resources.files("orderproof.migrations").iterdir():
        m = _NAME.match(entry.name)
        if m:
            out.append((int(m.group(1)), entry.name, entry.read_text(encoding="utf-8")))
    out.sort()
    versions = [v for v, _, _ in out]
    if len(versions) != len(set(versions)):
        raise RuntimeError(f"duplicate migration numbers: {versions}")
    return out


def migrate(url: str) -> list[str]:
    """Apply pending migrations. Returns the file names applied (empty if already up to date)."""
    applied: list[str] = []
    with psycopg.connect(url) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version int PRIMARY KEY, name text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        # Serialise concurrent migrate() calls (several worker processes starting at once).
        conn.execute("SELECT pg_advisory_xact_lock(4242)")
        done = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
        conn.commit()
        for version, name, sql in _migration_files():
            if version in done:
                continue
            with conn.transaction():
                conn.execute("SELECT pg_advisory_xact_lock(4242)")
                if conn.execute("SELECT 1 FROM schema_migrations WHERE version = %s", (version,)).fetchone():
                    continue
                conn.execute(sql)
                conn.execute("INSERT INTO schema_migrations (version, name) VALUES (%s, %s)", (version, name))
            applied.append(name)
    return applied


def connect(url: str, **kw) -> psycopg.Connection:
    return psycopg.connect(url, **kw)
