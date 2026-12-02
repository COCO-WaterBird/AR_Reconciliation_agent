"""
The business ledger on PostgreSQL.

``PostgresLedger`` *is* the SQLite :class:`~ar_reconciliation.ledger.store.Ledger`
with a different connection: every balance formula, invariant check, status
rule and identifier comes from the same Python code, so the two stores cannot
drift apart in their financial behaviour.  Only the plumbing differs:

* connections: one short psycopg connection per operation (as with SQLite),
  ``search_path`` set to the ledger's schema, ``?`` placeholders translated;
* write transactions: SQLite's ``BEGIN IMMEDIATE`` serialises every writer of
  the file.  Here each write transaction takes one transaction-scoped advisory
  lock per ledger schema first, which gives the same guarantee: the invariant
  checks of one writer can never interleave with another's;
* the schema comes from the Alembic migrations (``ar_reconciliation.db``),
  which add commit-time invariant triggers as a backstop.  A trigger refusal
  surfaces as :class:`LedgerError`, like the Python checks.

Install with ``pip install -e ".[pg]"``.  The DSN is never logged or shown in
an error message.
"""

from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal
from typing import Any, Iterable, Iterator

from ar_reconciliation.ledger.store import Ledger, LedgerError

__all__ = ["PostgresLedger", "SchemaNotMigrated"]


class SchemaNotMigrated(RuntimeError):
    """The ledger schema is missing or not at the expected migration."""


class _Row(dict):
    """A row readable by name and by position, like ``sqlite3.Row``."""

    __slots__ = ("_values",)

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return dict.__getitem__(self, key)


def _plain(value: Any) -> Any:
    # SUM() over BIGINT is NUMERIC in PostgreSQL; the ledger counts in integer cents.
    if isinstance(value, Decimal) and value == value.to_integral_value():
        return int(value)
    return value


def _row_factory(cursor):
    names = [column.name for column in cursor.description] if cursor.description else []

    def make(values):
        plain = [_plain(v) for v in values]
        row = _Row(zip(names, plain))
        row._values = plain
        return row

    return make


def _translate(sql: str) -> str:
    # The ledger's SQL uses sqlite "?" placeholders and contains no literal "?" or "%".
    return sql.replace("%", "%%").replace("?", "%s")


class _Connection:
    """The subset of the sqlite3 connection API the ledger uses."""

    def __init__(self, raw) -> None:
        self.raw = raw

    def execute(self, sql: str, params: Iterable[Any] = ()):
        return self.raw.execute(_translate(sql), tuple(params))

    def close(self) -> None:
        self.raw.close()


class PostgresLedger(Ledger):
    """The ledger in one PostgreSQL schema (see the module docstring)."""

    def __init__(self, dsn: str, schema: str = "ar") -> None:  # noqa: D107 - no file to create
        from ar_reconciliation.db.migrate import HEAD, current_revision, validate_schema_name

        self._dsn = dsn
        self.schema = validate_schema_name(schema)
        try:
            revision = current_revision(dsn, schema)
        except Exception as exc:  # noqa: BLE001 - never echo the DSN
            raise SchemaNotMigrated(f"Cannot open the PostgreSQL ledger ({type(exc).__name__}).") from None
        if revision != HEAD:
            raise SchemaNotMigrated(
                f"Ledger schema {schema!r} is at {revision or 'no revision'}, expected {HEAD}. "
                "Run: python -m ar_reconciliation.db upgrade --schema " + schema)

    def __repr__(self) -> str:
        return f"PostgresLedger(schema={self.schema!r})"

    # -- plumbing (the only overrides) --------------------------------------------------

    def _open(self, autocommit: bool):
        import psycopg

        return psycopg.connect(self._dsn, autocommit=autocommit, row_factory=_row_factory,
                               options=f"-c search_path={self.schema}")

    def _connect(self) -> _Connection:  # type: ignore[override]
        return _Connection(self._open(autocommit=True))

    @contextmanager
    def transaction(self) -> Iterator[_Connection]:  # type: ignore[override]
        import psycopg

        raw = self._open(autocommit=False)
        con = _Connection(raw)
        try:
            raw.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"ar.ledger:{self.schema}",))
            yield con
            try:
                raw.commit()
            except psycopg.errors.CheckViolation as exc:
                raise LedgerError(f"Not recorded: {exc.diag.message_primary}.") from None
        except BaseException:
            raw.rollback()
            raise
        finally:
            raw.close()

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        con = self._connect()
        try:
            return [dict(r) for r in con.execute(sql, params).fetchall()]
        finally:
            con.close()
