"""
PostgreSQL-only behaviour of the ledger: migrations, the commit-time
invariant triggers (a backstop below the Python checks) and parity with the
SQLite ledger through the real engine.

Marked ``pg``: runs only against the isolated *_test database
(AR_TEST_PG_DSN); every schema is created for the test and dropped after.
"""

from __future__ import annotations

import re
import uuid

import pytest

from ar_reconciliation.erp import MockERP
from ar_reconciliation.ledger import Ledger, LedgerError

from tests.test_ledger_contract import cash, erp_with, invoice, receipt, seed

pytestmark = pytest.mark.pg
psycopg = pytest.importorskip("psycopg")
pytest.importorskip("alembic")


@pytest.fixture
def schema(pg_test_dsn):
    name = f"t_{uuid.uuid4().hex[:12]}"
    yield name
    with psycopg.connect(pg_test_dsn, autocommit=True) as con:
        con.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')


def raw(dsn, schema):
    return psycopg.connect(dsn, options=f"-c search_path={schema}")


# ---------------------------------------------------------------------------
# Migrations
# ---------------------------------------------------------------------------

class TestMigrations:
    def test_upgrade_is_idempotent_and_downgrade_removes_the_ledger(self, pg_test_dsn, schema):
        from ar_reconciliation.db import HEAD, current_revision, downgrade, upgrade

        assert current_revision(pg_test_dsn, schema) is None
        upgrade(pg_test_dsn, schema)
        upgrade(pg_test_dsn, schema)
        assert current_revision(pg_test_dsn, schema) == HEAD
        downgrade(pg_test_dsn, schema, "base")
        with psycopg.connect(pg_test_dsn) as con:
            assert con.execute("SELECT to_regclass(%s)", (f"{schema}.allocations",)).fetchone()[0] is None

    def test_an_unmigrated_schema_is_refused_without_echoing_the_dsn(self, pg_test_dsn, schema):
        from ar_reconciliation.ledger.postgres import PostgresLedger, SchemaNotMigrated

        with pytest.raises(SchemaNotMigrated, match="python -m ar_reconciliation.db upgrade") as exc:
            PostgresLedger(pg_test_dsn, schema)
        assert pg_test_dsn not in str(exc.value)

    def test_an_unreachable_database_never_shows_the_dsn(self):
        from ar_reconciliation.ledger.postgres import PostgresLedger, SchemaNotMigrated

        dsn = "postgresql://ar:s3cret@localhost:1/ar_test"
        with pytest.raises(SchemaNotMigrated) as exc:
            PostgresLedger(dsn, "ar")
        assert "s3cret" not in str(exc.value) and exc.value.__cause__ is None

    @pytest.mark.parametrize("name", ["", "Ar", "ar;drop", "1ar", "a" * 64, 'x"y'])
    def test_schema_names_must_be_plain_identifiers(self, name):
        from ar_reconciliation.db import validate_schema_name

        with pytest.raises(ValueError):
            validate_schema_name(name)


# ---------------------------------------------------------------------------
# The database backstop: SQL that bypasses the Python checks is still refused
# ---------------------------------------------------------------------------

def _insert_allocation(con, ident, receipt_id, invoice_id, amount, status="CONFIRMED", kind="CASH"):
    con.execute(
        "INSERT INTO allocations (allocation_id, run_id, receipt_id, invoice_id, kind, currency, amount_cents, "
        "status, source, fingerprint, posting_key, created_at, updated_at) "
        "VALUES (%s, 'RUN-X', %s, %s, %s, 'USD', %s, %s, 'TEST', %s, %s, '2026', '2026')",
        (ident, receipt_id, invoice_id, kind, amount, status, "FP-" + ident, "PK-" + ident))


class TestBackstop:
    @pytest.fixture
    def ledger(self, pg_ledger_factory):
        store = pg_ledger_factory()
        seed(store, [receipt("B1", 1000)], [invoice("INV-1", 600), invoice("INV-2", 5000)])
        return store

    def test_an_over_allocated_receipt_is_refused_at_commit(self, ledger, pg_test_dsn):
        with raw(pg_test_dsn, ledger.schema) as con:
            _insert_allocation(con, "A1", "B1", "INV-2", 1200)
            with pytest.raises(psycopg.errors.CheckViolation, match="receipt B1 would be over-allocated"):
                con.commit()

    def test_an_over_applied_invoice_is_refused_at_commit(self, ledger, pg_test_dsn):
        with raw(pg_test_dsn, ledger.schema) as con:
            _insert_allocation(con, "A1", "B1", "INV-1", 700)
            with pytest.raises(psycopg.errors.CheckViolation, match="invoice INV-1 would be over-applied"):
                con.commit()

    def test_a_refusal_inside_a_ledger_transaction_is_a_ledger_error(self, ledger):
        with pytest.raises(LedgerError, match="over-allocated"):
            with ledger.transaction() as con:
                _insert_allocation(con.raw, "A1", "B1", "INV-2", 1200)
        assert ledger.allocations() == []

    def test_a_proposal_reserves_nothing_and_is_never_refused(self, ledger, pg_test_dsn):
        with raw(pg_test_dsn, ledger.schema) as con:
            _insert_allocation(con, "A1", "B1", "INV-2", 1200, status="PROPOSED")
            con.commit()
        assert ledger.receipt_balance("B1").available == 1000

    def test_a_correction_inside_the_transaction_is_seen_at_commit(self, ledger, pg_test_dsn):
        """record_run inserts CONFIRMED, then demotes a blocked set to PROPOSED in the same transaction."""
        with raw(pg_test_dsn, ledger.schema) as con:
            _insert_allocation(con, "A1", "B1", "INV-1", 700)
            con.execute("UPDATE allocations SET status = 'PROPOSED' WHERE allocation_id = 'A1'")
            con.commit()

    def test_a_posted_allocation_never_changes_and_nothing_is_deleted(self, pg_ledger_factory, pg_test_dsn, tmp_path):
        store = pg_ledger_factory()
        run_id, bank_df, _, _ = seed(store, [receipt("B1", 600)], [invoice("INV-1", 600)])
        store.record_run(run_id, bank_df, [cash("B1", "INV-1", 600)])
        store.refresh_ready()
        [a] = store.allocations()
        store.post_batch(store.create_batch([a["allocation_id"]], "Poster"),
                         erp_with(MockERP(tmp_path / "erp.db"), ("INV-1", 600, "USD")))
        for statement in ("UPDATE allocations SET amount_cents = 1", "UPDATE allocations SET status = 'CANCELLED'",
                          "DELETE FROM allocations", "DELETE FROM posting_lines", "UPDATE events SET detail = ''",
                          "DELETE FROM events"):
            with raw(pg_test_dsn, store.schema) as con:
                with pytest.raises(psycopg.errors.CheckViolation):
                    con.execute(statement)
        with raw(pg_test_dsn, store.schema) as con:        # bookkeeping columns may still move
            con.execute("UPDATE allocations SET updated_at = 'later', version = version + 1")
            con.commit()


# ---------------------------------------------------------------------------
# Parity with the SQLite ledger through the real engine
# ---------------------------------------------------------------------------

_RUN_ID = re.compile(r"RUN-\d{14}-[0-9A-F]{6}")
_COMPARED = ("allocation_id", "receipt_id", "invoice_id", "kind", "currency", "amount_cents", "ar_effect", "status",
             "source", "method", "fingerprint", "posting_key", "reason")


def _snapshot(store):
    allocations = sorted(
        tuple(_RUN_ID.sub("RUN", str(a[c])) for c in _COMPARED) for a in store.allocations())
    balances = sorted(
        (r["receipt_id"], tuple(vars(store.receipt_balance(r["receipt_id"])).values())) for r in store.receipt_rows())
    return allocations, balances


def _cycle(store, tmp_path, tag, enriched):
    from ar_reconciliation.config import AR_FILE, BANK_FILE, SAMPLE_DIR
    from ar_reconciliation.enrichment import load_inputs
    from ar_reconciliation.services import run_reconciliation

    inputs = None
    if enriched:
        demo = SAMPLE_DIR / "enriched"
        inputs = load_inputs(demo / "customer_master.csv", demo / "contract_schedule.csv", demo / "remittance_advice.csv")
    states = []
    for n in (1, 2):                                            # the second run sees only the open remainder
        run_reconciliation(BANK_FILE, AR_FILE, tmp_path / f"{tag}{n}.xlsx", verbose=False, ledger=store,
                           run_type="NEW", enrichment_inputs=inputs, build_report=False)
        states.append(_snapshot(store))
    store.refresh_ready()
    ready = [a["allocation_id"] for a in store.allocations(statuses=["READY_TO_POST"]) if a["kind"] == "CASH"][:15]
    erp = MockERP(tmp_path / f"{tag}_erp.db")
    import pandas as pd

    erp.seed_open_ar(pd.read_excel(AR_FILE, sheet_name="Open AR"))
    store.post_batch(store.create_batch(ready, "Poster"), erp)
    states.append(_snapshot(store))
    return states


@pytest.mark.parametrize("enriched", [False, True], ids=["bank+ar", "enriched-demo"])
def test_the_engine_gives_identical_ledgers_on_sqlite_and_postgres(enriched, pg_ledger_factory, tmp_path):
    sqlite_states = _cycle(Ledger(tmp_path / "ledger.db"), tmp_path, "s", enriched)
    pg_states = _cycle(pg_ledger_factory(), tmp_path, "p", enriched)
    for step, (lite, pg) in enumerate(zip(sqlite_states, pg_states), start=1):
        assert lite == pg, f"SQLite and PostgreSQL ledgers differ after step {step}"
    # The comparison is meaningful: many reserved allocations, balances for
    # every registered receipt, and real postings in the last step.
    allocations, balances = sqlite_states[-1]
    statuses = [a[_COMPARED.index("status")] for a in allocations]
    assert statuses.count("CONFIRMED") + statuses.count("READY_TO_POST") >= 50
    assert statuses.count("POSTED") >= 10
    assert len(balances) >= 150
