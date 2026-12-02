"""
Apply the Alembic migrations to one PostgreSQL schema.

    AR_PG_DSN=postgresql://user:pass@localhost:5432/ar_dev python -m ar_reconciliation.db upgrade --schema ar

The DSN is read from the environment or passed in; it is never printed or
logged.  Each schema carries its own ``alembic_version`` table, so a test can
migrate a throwaway schema without touching any other.
"""

from __future__ import annotations

import re
from pathlib import Path

__all__ = ["HEAD", "current_revision", "downgrade", "upgrade", "validate_schema_name"]

HEAD = "0001_ledger"
_MIGRATIONS = Path(__file__).resolve().parent / "migrations"
_SCHEMA_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def validate_schema_name(schema: str) -> str:
    """Schema names are interpolated into DDL, so only plain identifiers are accepted."""
    if not _SCHEMA_NAME.match(schema or ""):
        raise ValueError("A schema name must be a lower-case identifier (letters, digits, underscore).")
    return schema


def _sqlalchemy_url(dsn: str) -> str:
    for prefix in ("postgresql+psycopg://", "postgresql://", "postgres://"):
        if dsn.startswith(prefix):
            return "postgresql+psycopg://" + dsn[len(prefix):]
    raise ValueError("The DSN must be a postgresql:// URL.")


def _config(dsn: str, schema: str):
    from alembic.config import Config

    config = Config()
    config.set_main_option("script_location", str(_MIGRATIONS))
    config.attributes["url"] = _sqlalchemy_url(dsn)
    config.attributes["schema"] = validate_schema_name(schema)
    return config


def upgrade(dsn: str, schema: str = "ar", revision: str = "head") -> None:
    from alembic import command

    command.upgrade(_config(dsn, schema), revision)


def downgrade(dsn: str, schema: str = "ar", revision: str = "base") -> None:
    from alembic import command

    command.downgrade(_config(dsn, schema), revision)


def current_revision(dsn: str, schema: str = "ar") -> str | None:
    """The schema's applied revision, or None when it has never been migrated."""
    import psycopg

    validate_schema_name(schema)
    with psycopg.connect(dsn, autocommit=True) as con:
        exists = con.execute("SELECT to_regclass(%s)", (f"{schema}.alembic_version",)).fetchone()[0]
        if exists is None:
            return None
        row = con.execute(f'SELECT version_num FROM "{schema}".alembic_version').fetchone()
        return row[0] if row else None
