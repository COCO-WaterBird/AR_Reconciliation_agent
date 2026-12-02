"""
The business ledger: what has been allocated, confirmed and posted, across runs.

A result workbook is one run's view.  The ledger is the persistent record of
the business state that has to survive the next run and a restart: runs,
receipts, invoices, payment allocations, posting batches and rule versions.
It is a single SQLite file (Python's standard ``sqlite3``; no ORM).

Amount model (per receipt, one currency, integer cents)
-------------------------------------------------------
* ``G`` gross customer payment, ``N`` net bank settlement, ``F`` the fee the
  channel or bank withheld, with ``N + F = G`` (cash identity, enforced).
* ``E`` eligible AR application amount = ``N`` + the fees recognised as borne
  by the company (FEE allocations with ``ar_effect = 1`` in a reserving
  status).  A recognised company-borne fee lets AR be cleared at gross; an
  unrecognised one never does.
* ``C`` confirmed-not-posted CASH, ``P`` posted CASH, ``A = E - C - P`` the
  amount still available to allocate.  ``A >= 0`` always.

Allocation kinds and the controls they belong to:

==========  ================  =================  ===============================
Kind        Reduces invoice   Uses receipt E     Control
==========  ================  =================  ===============================
CASH        yes               yes                Cash (applied) and AR (cash)
FEE         no                no (adds to E      Cash identity N + F = G
                              when company-borne)
DISCOUNT,   yes               no                 AR roll-forward (non-cash)
DEDUCTION,
ROUNDING
FX          reserved, not implemented (cross-currency stays in review)
==========  ================  =================  ===============================

Per invoice: ``remaining = known ERP open - posted since that balance was
recorded - reserving unposted allocations (CASH + non-cash) >= 0``.

Statuses: PROPOSED (not reserved; superseded by the next run) -> CONFIRMED ->
READY_TO_POST -> POSTING -> POSTED, or POSTING_FAILED (still reserved,
retryable), or CANCELLED (an unposted allocation withdrawn).  A posted
allocation is never changed or deleted.

Every write that reserves money runs in one ``BEGIN IMMEDIATE`` transaction
and re-checks the invariants; a violating allocation is stored as PROPOSED
with the reason, never reserved.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

__all__ = [
    "KINDS", "NONCASH_KINDS", "AUTHORIZED_KINDS", "RESERVING", "UNPOSTED_RESERVING",
    "Ledger", "LedgerError", "ReceiptBalance", "default_ledger_path",
]

KINDS = ("CASH", "FEE", "DISCOUNT", "DEDUCTION", "ROUNDING", "FX")
NONCASH_KINDS = ("DISCOUNT", "DEDUCTION", "ROUNDING", "FX")
# Non-cash adjustments that need financial authorization (E1/G1 maker-checker:
# an AR Analyst submits, a different Finance Approver approves).  They reach
# CONFIRMED only through the authorized apply path (record_review/record_reviews
# from apply_decisions), never through a plain reviewer confirmation.
AUTHORIZED_KINDS = ("DISCOUNT", "DEDUCTION")
STATUSES = ("PROPOSED", "CONFIRMED", "READY_TO_POST", "POSTING", "POSTED", "POSTING_FAILED", "CANCELLED")
RESERVING = ("CONFIRMED", "READY_TO_POST", "POSTING", "POSTED", "POSTING_FAILED")
UNPOSTED_RESERVING = ("CONFIRMED", "READY_TO_POST", "POSTING", "POSTING_FAILED")
SCHEMA_VERSION = 1

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    run_type TEXT NOT NULL CHECK (run_type IN ('NEW', 'REPROCESS')),
    started_at TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    rule_version TEXT NOT NULL DEFAULT '',
    bank_file TEXT NOT NULL DEFAULT '',
    ar_file TEXT NOT NULL DEFAULT '',
    result_path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS receipts (
    receipt_id TEXT PRIMARY KEY,
    currency TEXT NOT NULL,
    customer_id TEXT NOT NULL DEFAULT '',
    value_date TEXT NOT NULL DEFAULT '',
    gross_cents INTEGER NOT NULL,
    net_cents INTEGER NOT NULL,
    fee_cents INTEGER NOT NULL DEFAULT 0,
    fee_type TEXT NOT NULL DEFAULT '',
    first_run_id TEXT NOT NULL,
    CHECK (net_cents + fee_cents = gross_cents)
);
CREATE TABLE IF NOT EXISTS invoices (
    invoice_id TEXT PRIMARY KEY,
    invoice_number TEXT NOT NULL,
    customer_id TEXT NOT NULL DEFAULT '',
    currency TEXT NOT NULL,
    open_cents INTEGER NOT NULL CHECK (open_cents >= 0),
    posted_at_record_cents INTEGER NOT NULL DEFAULT 0,
    recorded_run_id TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS allocations (
    allocation_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    invoice_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL CHECK (kind IN {KINDS}),
    currency TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    ar_effect INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL CHECK (status IN {STATUSES}),
    source TEXT NOT NULL,
    method TEXT NOT NULL DEFAULT '',
    fingerprint TEXT NOT NULL UNIQUE,
    posting_key TEXT NOT NULL UNIQUE,
    original_proposal TEXT NOT NULL DEFAULT '',
    reviewer TEXT NOT NULL DEFAULT '',
    reviewed_at TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    evidence_refs TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    CHECK (kind = 'FEE' OR invoice_id <> '')
);
CREATE INDEX IF NOT EXISTS allocations_receipt ON allocations (receipt_id, status);
CREATE INDEX IF NOT EXISTS allocations_invoice ON allocations (invoice_id, status);
CREATE TABLE IF NOT EXISTS posting_batches (
    batch_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS posting_lines (
    line_id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL REFERENCES posting_batches (batch_id),
    allocation_id TEXT NOT NULL REFERENCES allocations (allocation_id),
    posting_key TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('IN_PROGRESS', 'POSTED', 'FAILED')),
    attempts INTEGER NOT NULL DEFAULT 0,
    erp_reference TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_live_posting_line
    ON posting_lines (allocation_id) WHERE status IN ('IN_PROGRESS', 'POSTED');
CREATE TABLE IF NOT EXISTS rule_versions (
    version TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    config_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    event TEXT NOT NULL,
    ref TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT ''
);
"""


class LedgerError(ValueError):
    """A ledger operation that would break a financial invariant."""


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _sha(*parts: Any) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()


def _key(value: Any) -> str:
    """Ledger identity: trimmed, single-spaced, upper case; readable IDs (BTRX-000001, USD) are kept."""
    from ar_reconciliation.core.primitives import normalize_text

    return normalize_text(value).upper()


def default_ledger_path() -> Path:
    import os

    from ar_reconciliation.config import PROJECT_ROOT

    return Path(os.environ.get("AR_LEDGER_PATH") or PROJECT_ROOT / "data" / "ledger" / "ar_ledger.db")


@dataclass
class ReceiptBalance:
    receipt_id: str
    currency: str
    gross: int          # G
    net: int            # N
    fee: int            # F stated (bank or settlement)
    fee_recognized: int  # company-borne fee recognised (in E)
    eligible: int       # E
    confirmed: int      # C (CASH, reserving, not posted)
    posted: int         # P (CASH, posted)
    available: int      # A = E - C - P
    proposed: int       # CASH proposals awaiting review (not reserved)

    @property
    def unexplained(self) -> int:
        """Stated fee not (yet) recognised: G - E."""
        return self.gross - self.eligible


class Ledger:
    """The ledger file.  Every method opens a short connection; nothing is cached."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path else default_ledger_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as con:
            con.executescript(_SCHEMA)
            con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    # -- plumbing -------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys = ON")
        return con

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """One write transaction; BEGIN IMMEDIATE takes the write lock up front."""
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            yield con
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        con = self._connect()
        try:
            return [dict(r) for r in con.execute(sql, tuple(params)).fetchall()]
        finally:
            con.close()

    @staticmethod
    def _event(con: sqlite3.Connection, event: str, ref: str = "", detail: str = "") -> None:
        con.execute("INSERT INTO events (at, event, ref, detail) VALUES (?, ?, ?, ?)", (_now(), event, ref, detail))

    # -- runs and rule versions --------------------------------------------------

    def start_run(self, run_type: str, batch_id: str, rules: dict[str, Any] | None = None,
                  bank_file: str = "", ar_file: str = "") -> str:
        with self.transaction() as con:
            # Unique per run: the UTC second plus a random suffix, re-drawn if
            # taken.  (The suffix used to be a hash of batch + second + type, so
            # two runs of one batch in the same second got the same ID.)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
            while True:
                run_id = f"RUN-{stamp}-{secrets.token_hex(3).upper()}"
                if con.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone() is None:
                    break
            version = ""
            if rules:
                version = str(rules.get("version", ""))
                clean = {k: v for k, v in rules.items() if k != "_source"}
                con.execute(
                    "INSERT INTO rule_versions (version, sha256, recorded_at, author, config_json) "
                    "VALUES (?, ?, ?, ?, ?) ON CONFLICT (version) DO NOTHING",
                    (version, _sha(json.dumps(clean, sort_keys=True)), _now(), str(rules.get("saved_by", "")),
                     json.dumps(clean, sort_keys=True)))
            con.execute(
                "INSERT INTO runs (run_id, run_type, started_at, batch_id, rule_version, bank_file, ar_file, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'RUNNING')",
                (run_id, run_type, _now(), batch_id, version, bank_file, ar_file))
        return run_id

    def finish_run(self, run_id: str, status: str, result_path: str = "", summary: dict | None = None) -> None:
        with self.transaction() as con:
            con.execute("UPDATE runs SET status = ?, result_path = ?, summary = ? WHERE run_id = ?",
                        (status, result_path, json.dumps(summary or {}), run_id))

    def runs(self) -> list[dict[str, Any]]:
        return self.query("SELECT * FROM runs ORDER BY started_at DESC, run_id DESC")

    def latest_run(self, run_type: str | None = None) -> dict[str, Any] | None:
        sql = "SELECT * FROM runs WHERE status = 'COMPLETED'"
        params: list[Any] = []
        if run_type:
            sql += " AND run_type = ?"
            params.append(run_type)
        rows = self.query(sql + " ORDER BY started_at DESC, run_id DESC LIMIT 1", params)
        return rows[0] if rows else None

    def rule_versions(self) -> list[dict[str, Any]]:
        return self.query("SELECT version, sha256, recorded_at, author FROM rule_versions ORDER BY recorded_at DESC")

    # -- sources ---------------------------------------------------------------

    def register_sources(self, bank_df, ar_df, run_id: str) -> dict[str, str]:
        """
        Record the receipts and invoices of a run.

        A receipt is registered once; a later file that states different
        amounts for the same receipt ID is a conflict (returned, so the engine
        holds it out).  An invoice balance is refreshed from a newer AR file,
        unless the file is older than what the ledger already knows (a stale
        snapshot that would re-open posted cash): then the lower balance is kept.
        """
        conflicts: dict[str, str] = {}
        with self.transaction() as con:
            for _, row in bank_df.iterrows():
                txn = _key(row.get("Bank Transaction ID", ""))
                if not txn or str(row.get("__dq_reason", "") or ""):
                    continue
                gross, fee, net = int(row["__gross_amount_cents"]), int(row["__bank_fee_cents"]), int(row["__net_amount_cents"])
                if gross <= 0 or net + fee != gross:
                    continue
                currency = _key(row.get("__currency_key", ""))
                existing = con.execute("SELECT * FROM receipts WHERE receipt_id = ?", (txn,)).fetchone()
                if existing is None:
                    con.execute(
                        "INSERT INTO receipts (receipt_id, currency, customer_id, value_date, gross_cents, net_cents, "
                        "fee_cents, fee_type, first_run_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (txn, currency, _key(row.get("__customer_key", "")), str(row.get("Value Date", ""))[:10],
                         gross, net, fee, "Bank Fee" if fee else "", run_id))
                elif (existing["gross_cents"], existing["net_cents"], existing["fee_cents"], existing["currency"]) != (
                        gross, net, fee, currency):
                    reason = (f"Receipt {txn} was registered in the ledger with gross {existing['gross_cents'] / 100:,.2f} "
                              f"{existing['currency']}, net {existing['net_cents'] / 100:,.2f}; this file states gross "
                              f"{gross / 100:,.2f} {currency}, net {net / 100:,.2f}. Resolve the duplicate or corrected "
                              "import before applying it")
                    conflicts[txn] = reason
                    self._event(con, "Receipt conflict", txn, reason)
            posted = self._posted_by_invoice(con)
            for _, row in ar_df.iterrows():
                number = str(row.get("Invoice Number", "") or "").strip()
                inv = _key(number)
                if not inv or str(row.get("__dq_reason", "") or ""):
                    continue
                file_open = max(int(row["__ar_original_open_cents"]), 0)
                currency = _key(row.get("__currency_key", ""))
                existing = con.execute("SELECT * FROM invoices WHERE invoice_id = ?", (inv,)).fetchone()
                posted_now = posted.get(inv, 0)
                if existing is None:
                    con.execute(
                        "INSERT INTO invoices (invoice_id, invoice_number, customer_id, currency, open_cents, "
                        "posted_at_record_cents, recorded_run_id, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (inv, number, _key(row.get("__customer_key", "")), currency, file_open, posted_now, run_id, _now()))
                    continue
                known = existing["open_cents"] - (posted_now - existing["posted_at_record_cents"])
                if file_open > known:
                    self._event(con, "Stale AR balance ignored", inv,
                                f"The AR file states {file_open / 100:,.2f} open; the ledger knows {known / 100:,.2f} "
                                "after postings. The lower balance is used.")
                    continue
                con.execute("UPDATE invoices SET open_cents = ?, posted_at_record_cents = ?, recorded_run_id = ?, "
                            "recorded_at = ? WHERE invoice_id = ?", (file_open, posted_now, run_id, _now(), inv))
        return conflicts

    @staticmethod
    def _posted_by_invoice(con: sqlite3.Connection) -> dict[str, int]:
        rows = con.execute(
            "SELECT invoice_id, SUM(amount_cents) AS s FROM allocations WHERE status = 'POSTED' "
            "AND kind IN ('CASH', 'DISCOUNT', 'DEDUCTION', 'ROUNDING', 'FX') GROUP BY invoice_id").fetchall()
        return {r["invoice_id"]: int(r["s"]) for r in rows}

    # -- balances ---------------------------------------------------------------

    @staticmethod
    def _receipt_balance(con: sqlite3.Connection, receipt_id: str) -> ReceiptBalance | None:
        r = con.execute("SELECT * FROM receipts WHERE receipt_id = ?", (receipt_id,)).fetchone()
        if r is None:
            return None

        def total(kind: str, statuses: tuple[str, ...], extra: str = "") -> int:
            marks = ",".join("?" * len(statuses))
            value = con.execute(
                f"SELECT COALESCE(SUM(amount_cents), 0) FROM allocations WHERE receipt_id = ? AND kind = ? "
                f"AND status IN ({marks}) {extra}", (receipt_id, kind, *statuses)).fetchone()[0]
            return int(value)

        fee_recognized = min(total("FEE", RESERVING, "AND ar_effect = 1"), r["fee_cents"])
        eligible = r["net_cents"] + fee_recognized
        confirmed = total("CASH", UNPOSTED_RESERVING)
        posted = total("CASH", ("POSTED",))
        return ReceiptBalance(
            receipt_id=receipt_id, currency=r["currency"], gross=r["gross_cents"], net=r["net_cents"],
            fee=r["fee_cents"], fee_recognized=fee_recognized, eligible=eligible, confirmed=confirmed, posted=posted,
            available=eligible - confirmed - posted, proposed=total("CASH", ("PROPOSED",)))

    def receipt_balance(self, receipt_id: str) -> ReceiptBalance | None:
        con = self._connect()
        try:
            return self._receipt_balance(con, _key(receipt_id))
        finally:
            con.close()

    @staticmethod
    def _invoice_remaining(con: sqlite3.Connection, invoice_id: str) -> int | None:
        inv = con.execute("SELECT * FROM invoices WHERE invoice_id = ?", (invoice_id,)).fetchone()
        if inv is None:
            return None
        posted = con.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) FROM allocations WHERE invoice_id = ? AND status = 'POSTED' "
            "AND kind <> 'FEE'", (invoice_id,)).fetchone()[0]
        marks = ",".join("?" * len(UNPOSTED_RESERVING))
        unposted = con.execute(
            f"SELECT COALESCE(SUM(amount_cents), 0) FROM allocations WHERE invoice_id = ? AND kind <> 'FEE' "
            f"AND status IN ({marks})", (invoice_id, *UNPOSTED_RESERVING)).fetchone()[0]
        return inv["open_cents"] - (int(posted) - inv["posted_at_record_cents"]) - int(unposted)

    def invoice_remaining(self, invoice: str) -> int | None:
        con = self._connect()
        try:
            return self._invoice_remaining(con, _key(invoice))
        finally:
            con.close()

    def _violations(self, con: sqlite3.Connection, receipt_ids: set[str], invoice_ids: set[str]) -> list[str]:
        problems = []
        for receipt in sorted(receipt_ids):
            balance = self._receipt_balance(con, receipt)
            if balance is not None and balance.available < 0:
                problems.append(f"receipt {receipt} would be over-allocated by {-balance.available / 100:,.2f} "
                                f"(eligible {balance.eligible / 100:,.2f})")
        for invoice in sorted(invoice_ids):
            remaining = self._invoice_remaining(con, invoice)
            if remaining is not None and remaining < 0:
                problems.append(f"invoice {invoice} would be over-applied by {-remaining / 100:,.2f}")
        return problems

    # -- engine integration ------------------------------------------------------

    def reservations(self, bank_df, ar_df):
        """
        Hand the engine only what is still open.

        A receipt with reserving allocations is matched for ``A`` only (its
        fee already decided); a receipt with nothing left is flagged settled.
        An invoice is matched for its remaining balance.  Receipts and
        invoices without ledger history are untouched, so a first run is the
        same as a run without a ledger.
        """
        from ar_reconciliation.core.schema import OUT_LEDGER_RESERVED_COL

        bank_df = bank_df.copy()
        ar_df = ar_df.copy()
        bank_df[OUT_LEDGER_RESERVED_COL] = 0.0
        bank_df["__ledger_settled"] = False
        ar_df[OUT_LEDGER_RESERVED_COL] = 0.0
        con = self._connect()
        try:
            for index, row in bank_df.iterrows():
                txn = _key(row.get("Bank Transaction ID", ""))
                balance = self._receipt_balance(con, txn) if txn else None
                if balance is None or (balance.confirmed + balance.posted == 0 and balance.fee_recognized == 0):
                    continue
                available = max(balance.available, 0)
                bank_df.at[index, OUT_LEDGER_RESERVED_COL] = (balance.gross - available) / 100
                bank_df.at[index, "__gross_amount_cents"] = available
                bank_df.at[index, "__bank_fee_cents"] = 0
                bank_df.at[index, "__net_amount_cents"] = available
                bank_df.at[index, "__ledger_settled"] = available == 0
            for index, row in ar_df.iterrows():
                inv = _key(row.get("Invoice Number", ""))
                remaining = self._invoice_remaining(con, inv) if inv else None
                if remaining is None:
                    continue
                file_open = int(row["__ar_original_open_cents"])
                remaining = max(min(remaining, file_open), 0)
                if remaining == file_open:
                    continue
                ar_df.at[index, OUT_LEDGER_RESERVED_COL] = (file_open - remaining) / 100
                ar_df.at[index, "__ar_original_open_cents"] = remaining
                ar_df.at[index, "__ar_open_amount_cents"] = remaining
        finally:
            con.close()
        return bank_df, ar_df

    def record_run(self, run_id: str, bank_df, allocation_rows: list[dict[str, Any]],
                   deduction_rows: list[dict[str, Any]] | None = None) -> dict[str, int]:
        """
        Record one engine run's allocations.

        Proposals from earlier runs for the receipts this run processed are
        superseded.  An allocation set that would break an invariant is kept
        as a proposal with the reason - never reserved.
        """
        from ar_reconciliation.core.primitives import money_to_cents

        by_receipt: dict[str, list[dict[str, Any]]] = {}
        for row in allocation_rows:
            by_receipt.setdefault(_key(row["receipt"]), []).append(row)
        bank_by = {_key(r.get("Bank Transaction ID", "")): r for _, r in bank_df.iterrows()}
        counts = {"confirmed": 0, "proposed": 0, "blocked": 0, "superseded": 0}
        with self.transaction() as con:
            processed = [t for t, r in bank_by.items() if t and not bool(r.get("__ledger_settled", False))]
            for txn in processed:
                cur = con.execute(
                    "UPDATE allocations SET status = 'CANCELLED', reason = ?, updated_at = ?, version = version + 1 "
                    "WHERE receipt_id = ? AND status = 'PROPOSED' AND run_id <> ?",
                    (f"Superseded by run {run_id}", _now(), txn, run_id))
                counts["superseded"] += cur.rowcount
            for txn, rows in by_receipt.items():
                bank = bank_by.get(txn)
                receipt = con.execute("SELECT * FROM receipts WHERE receipt_id = ?", (txn,)).fetchone()
                if bank is None or receipt is None:
                    continue
                methods = " ".join(str(r.get("method", "")) for r in rows)
                cash = [dict(r) for r in rows]
                total_cash = sum(r["amount"] for r in cash)
                prior = self._receipt_balance(con, txn)
                fee_now = int(bank.get("__bank_fee_cents", 0) or 0)
                fee_rows: list[dict[str, Any]] = []
                fee_effect = 0
                if fee_now > 0 and prior is not None and prior.fee_recognized == 0:
                    # AR cleared at gross -> the fee is company-borne and part of E.
                    fee_effect = 1 if total_cash > int(bank.get("__net_amount_cents", 0)) else 0
                    fee_rows.append({"receipt": txn, "invoice": "", "kind": "FEE", "amount": fee_now,
                                     "method": "Bank Fee (bank statement)", "source": "ENGINE", "ar_effect": fee_effect})
                ceiling = (prior.available if prior else 0) + (fee_now if fee_effect else 0)
                if total_cash > ceiling > 0 and cash:
                    # Rounding / small write-off absorbed by the engine: the cash
                    # part is capped at what the receipt can carry, the rest is a
                    # non-cash ROUNDING item on the last invoice.
                    excess = total_cash - ceiling
                    cash[-1]["amount"] -= excess
                    cash.append({**cash[-1], "kind": "ROUNDING", "amount": excess,
                                 "method": f"{cash[-1].get('method', '')} (rounding absorbed)"})
                try:
                    settlement_fee = float(bank.get("Recognized Settlement Fee", 0) or 0) > 0
                except (TypeError, ValueError):
                    settlement_fee = False
                if settlement_fee:
                    for row in fee_rows:
                        row["method"] = f"{bank.get('Fee Type', '') or 'Processing Fee'} (settlement {bank.get('Settlement ID', '')})"
                # A bank-statement fee waits for a reviewer (as before); a fee the
                # versioned policy recognised from a settlement does not.
                needs_review = (fee_rows and not settlement_fee) or any(
                    m in methods for m in ("Fee", "Rounding", "Small Residual", "Amount Combination - "))
                status = "PROPOSED" if needs_review else "CONFIRMED"
                for item in fee_rows + cash:
                    item.setdefault("kind", "CASH")
                    if item["amount"] <= 0:
                        continue
                    self._insert(con, run_id, item, status, receipt["currency"])
                problems = self._violations(con, {txn}, {_key(r["invoice"]) for r in cash if r.get("invoice")})
                if problems and status == "CONFIRMED":
                    con.execute("UPDATE allocations SET status = 'PROPOSED', reason = ?, updated_at = ? "
                                "WHERE receipt_id = ? AND run_id = ? AND status = 'CONFIRMED'",
                                ("Blocked by ledger control: " + "; ".join(problems), _now(), txn, run_id))
                    self._event(con, "Allocation blocked", txn, "; ".join(problems))
                    counts["blocked"] += 1
                    status = "PROPOSED"
                counts["confirmed" if status == "CONFIRMED" else "proposed"] += 1
            for row in deduction_rows or []:
                # Proposed deductions (G1) stay proposals until a reviewer decides.
                txn = _key(row.get("Bank Transaction ID", ""))
                if con.execute("SELECT 1 FROM receipts WHERE receipt_id = ?", (txn,)).fetchone() is None:
                    continue
                self._insert(con, run_id, {
                    "receipt": txn, "invoice": row.get("Invoice Number", ""), "kind": "DEDUCTION",
                    "amount": money_to_cents(row.get("Deduction Amount", 0)), "source": "STRUCTURED",
                    "method": f"{row.get('Deduction Code', '')} {row.get('Authorization', '')}".strip()},
                    "PROPOSED", row.get("Currency", ""))
        return counts

    def _insert(self, con: sqlite3.Connection, run_id: str, item: dict[str, Any], status: str, currency: str,
                reviewer: str = "", reason: str = "", evidence: str = "", original: str = "") -> str:
        """Insert (or re-activate) one allocation; identical content is never stored twice."""
        receipt, invoice, kind = _key(item["receipt"]), _key(item.get("invoice", "")), item.get("kind", "CASH")
        amount, source = int(item["amount"]), item.get("source", "ENGINE")
        fingerprint = _sha(receipt, invoice, kind, amount, source)
        allocation_id = "ALC-" + fingerprint[:16].upper()
        posting_key = "PK-" + _sha(allocation_id, kind, amount)[:20].upper()
        existing = con.execute("SELECT status FROM allocations WHERE fingerprint = ?", (fingerprint,)).fetchone()
        now = _now()
        if existing is not None:
            if existing["status"] in ("CANCELLED", "PROPOSED"):
                con.execute("UPDATE allocations SET status = ?, run_id = ?, reason = ?, reviewer = ?, reviewed_at = ?, "
                            "updated_at = ?, version = version + 1 WHERE fingerprint = ?",
                            (status, run_id, reason, reviewer, now if reviewer else "", now, fingerprint))
            return allocation_id
        con.execute(
            "INSERT INTO allocations (allocation_id, run_id, receipt_id, invoice_id, kind, currency, amount_cents, "
            "ar_effect, status, source, method, fingerprint, posting_key, original_proposal, reviewer, reviewed_at, "
            "reason, evidence_refs, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (allocation_id, run_id, receipt, invoice, kind, _key(currency), amount, int(item.get("ar_effect", 1)),
             status, source, str(item.get("method", "")), fingerprint, posting_key, original, reviewer,
             now if reviewer else "", reason, evidence, now, now))
        return allocation_id

    # -- review integration -------------------------------------------------------

    def record_review(self, receipt_id: str, items: list[dict[str, Any]], reviewer: str, source: str,
                      reason: str = "", evidence: str = "", original: str = "", run_id: str = "") -> list[str]:
        """
        Record allocations a reviewer approved (they were already validated by the
        deterministic resolution checks).  Raises LedgerError, and stores
        nothing, if they would over-allocate the receipt or an invoice.
        """
        receipt_id = _key(receipt_id)
        run_id = run_id or (self.latest_run() or {}).get("run_id", "REVIEW")
        ids: list[str] = []
        with self.transaction() as con:
            receipt = con.execute("SELECT * FROM receipts WHERE receipt_id = ?", (receipt_id,)).fetchone()
            if receipt is None:
                raise LedgerError(f"Receipt {receipt_id} is not registered in the ledger.")
            for item in items:
                ids.append(self._insert(con, run_id, {**item, "receipt": receipt_id, "source": source}, "CONFIRMED",
                                        receipt["currency"], reviewer=reviewer, reason=reason, evidence=evidence,
                                        original=original))
            problems = self._violations(con, {receipt_id}, {_key(i.get("invoice", "")) for i in items if i.get("invoice")})
            if problems:
                raise LedgerError("Not recorded: " + "; ".join(problems) + ".")
            self._event(con, "Review allocation confirmed", receipt_id, f"{len(items)} item(s) by {reviewer}")
        return ids

    def record_reviews(self, entries: list[dict[str, Any]], run_id: str = "") -> int:
        """
        Record several reviewed receipts in ONE transaction (all or nothing).

        Each entry: receipt, items (invoice/kind/amount), reviewer, source,
        reason, evidence, original.  Raises LedgerError and stores nothing if
        any receipt or invoice would be over-allocated.
        """
        run_id = run_id or (self.latest_run() or {}).get("run_id", "REVIEW")
        stored = 0
        with self.transaction() as con:
            touched_receipts: set[str] = set()
            touched_invoices: set[str] = set()
            for entry in entries:
                receipt_id = _key(entry["receipt"])
                receipt = con.execute("SELECT * FROM receipts WHERE receipt_id = ?", (receipt_id,)).fetchone()
                if receipt is None:
                    raise LedgerError(f"Receipt {receipt_id} is not registered in the ledger.")
                for item in entry["items"]:
                    if int(item["amount"]) <= 0:
                        continue
                    self._insert(con, run_id, {**item, "receipt": receipt_id, "source": item.get("source", entry["source"])},
                                 "CONFIRMED", receipt["currency"], reviewer=entry.get("reviewer", ""),
                                 reason=entry.get("reason", ""), evidence=entry.get("evidence", ""),
                                 original=entry.get("original", ""))
                    stored += 1
                    if item.get("invoice"):
                        touched_invoices.add(_key(item["invoice"]))
                touched_receipts.add(receipt_id)
            problems = self._violations(con, touched_receipts, touched_invoices)
            if problems:
                raise LedgerError("Not recorded: " + "; ".join(problems) + ".")
            for receipt_id in touched_receipts:
                self._event(con, "Review allocation confirmed", receipt_id, f"run {run_id}")
        return stored

    def confirm_proposals(self, receipt_id: str, reviewer: str, reason: str = "") -> int:
        """
        A reviewer confirms the engine's proposals for a receipt (re-checked).

        Discount and deduction proposals are NOT confirmed here: they need
        independent financial authorization and are recorded only by the
        authorized apply path.  They stay PROPOSED (not reserved).  Raises
        LedgerError if such proposals are all that is pending.
        """
        receipt_id = _key(receipt_id)
        held = f"({','.join('?' * len(AUTHORIZED_KINDS))})"
        with self.transaction() as con:
            rows = con.execute("SELECT allocation_id, invoice_id FROM allocations WHERE receipt_id = ? "
                               f"AND status = 'PROPOSED' AND kind NOT IN {held}",
                               (receipt_id, *AUTHORIZED_KINDS)).fetchall()
            if not rows:
                pending = con.execute("SELECT COUNT(*) FROM allocations WHERE receipt_id = ? AND status = 'PROPOSED' "
                                      f"AND kind IN {held}", (receipt_id, *AUTHORIZED_KINDS)).fetchone()[0]
                if pending:
                    raise LedgerError(
                        f"Cannot confirm: {pending} discount/deduction proposal(s) need independent authorization "
                        "(an AR Analyst submits, a different Finance Approver approves) and are applied only through "
                        "Apply Approved Decisions.")
                return 0
            con.execute("UPDATE allocations SET status = 'CONFIRMED', reviewer = ?, reviewed_at = ?, reason = ?, "
                        "updated_at = ?, version = version + 1 WHERE receipt_id = ? AND status = 'PROPOSED' "
                        f"AND kind NOT IN {held}",
                        (reviewer, _now(), reason, _now(), receipt_id, *AUTHORIZED_KINDS))
            problems = self._violations(con, {receipt_id}, {r["invoice_id"] for r in rows if r["invoice_id"]})
            if problems:
                raise LedgerError("Cannot confirm: " + "; ".join(problems) + ".")
            self._event(con, "Proposals confirmed", receipt_id, f"{len(rows)} by {reviewer}")
            return len(rows)

    def cancel_unposted(self, receipt_id: str, reviewer: str, reason: str) -> int:
        """Withdraw a receipt's unposted allocations (posted ones are never touched)."""
        if not reason.strip():
            raise LedgerError("A reason is required to withdraw allocations.")
        receipt_id = _key(receipt_id)
        with self.transaction() as con:
            cur = con.execute(
                "UPDATE allocations SET status = 'CANCELLED', reviewer = ?, reviewed_at = ?, reason = ?, updated_at = ?, "
                "version = version + 1 WHERE receipt_id = ? AND status IN ('PROPOSED', 'CONFIRMED', 'READY_TO_POST', "
                "'POSTING_FAILED')", (reviewer, _now(), reason, _now(), receipt_id))
            self._event(con, "Allocations withdrawn", receipt_id, f"{cur.rowcount} by {reviewer}: {reason}")
            return cur.rowcount

    # -- read models --------------------------------------------------------------------

    def allocations(self, receipt_id: str | None = None, statuses: Iterable[str] | None = None) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM allocations WHERE 1 = 1", []
        if receipt_id:
            sql += " AND receipt_id = ?"
            params.append(_key(receipt_id))
        if statuses:
            statuses = list(statuses)
            sql += f" AND status IN ({','.join('?' * len(statuses))})"
            params.extend(statuses)
        return self.query(sql + " ORDER BY receipt_id, kind, invoice_id", params)

    def receipt_rows(self) -> list[dict[str, Any]]:
        """One row per receipt with the amount model and its matching / posting status."""
        out = []
        con = self._connect()
        try:
            for r in con.execute("SELECT receipt_id FROM receipts ORDER BY receipt_id").fetchall():
                b = self._receipt_balance(con, r["receipt_id"])
                statuses = [x["status"] for x in con.execute(
                    "SELECT status, source FROM allocations WHERE receipt_id = ? AND status <> 'CANCELLED'",
                    (r["receipt_id"],)).fetchall()]
                sources = {x["source"] for x in con.execute(
                    "SELECT source FROM allocations WHERE receipt_id = ? AND kind = 'CASH' AND status IN "
                    f"({','.join('?' * len(RESERVING))})", (r["receipt_id"], *RESERVING)).fetchall()}
                out.append({**b.__dict__, "unexplained": b.unexplained,
                            "matching_status": _matching_status(b, statuses, sources),
                            "posting_status": _posting_status(statuses)})
        finally:
            con.close()
        return out

    def events(self, limit: int = 200) -> list[dict[str, Any]]:
        return self.query("SELECT * FROM events ORDER BY event_id DESC LIMIT ?", (limit,))

    # -- posting ----------------------------------------------------------------------

    def refresh_ready(self) -> int:
        """Promote CONFIRMED allocations whose receipt and invoices pass the ledger controls."""
        promoted = 0
        with self.transaction() as con:
            rows = con.execute("SELECT allocation_id, receipt_id, invoice_id FROM allocations WHERE status = 'CONFIRMED'").fetchall()
            for row in rows:
                if not self._violations(con, {row["receipt_id"]}, {row["invoice_id"]} if row["invoice_id"] else set()):
                    con.execute("UPDATE allocations SET status = 'READY_TO_POST', updated_at = ?, version = version + 1 "
                                "WHERE allocation_id = ? AND status = 'CONFIRMED'", (_now(), row["allocation_id"]))
                    promoted += 1
        return promoted

    def create_batch(self, allocation_ids: Iterable[str], created_by: str) -> str:
        """
        Group Ready-to-Post allocations into a posting batch (batch-level idempotency).

        The receipt's recognised FEE is added automatically, so the ERP never
        receives cash applications beyond what the clearing account holds.  The
        same set of allocations always gives the same batch.
        """
        wanted = {a for a in allocation_ids}
        with self.transaction() as con:
            if not wanted:
                raise LedgerError("Select at least one allocation to post.")
            marks = ",".join("?" * len(wanted))
            rows = con.execute(f"SELECT * FROM allocations WHERE allocation_id IN ({marks})", tuple(wanted)).fetchall()
            not_ready = [r["allocation_id"] for r in rows if r["status"] not in ("READY_TO_POST", "POSTING_FAILED")]
            if not_ready or len(rows) != len(wanted):
                raise LedgerError("Only Ready to Post (or failed) allocations can be posted: "
                                  + ", ".join(not_ready or sorted(wanted - {r['allocation_id'] for r in rows})))
            receipts = {r["receipt_id"] for r in rows}
            fees = con.execute(
                f"SELECT * FROM allocations WHERE kind = 'FEE' AND status IN ('READY_TO_POST', 'POSTING_FAILED') "
                f"AND receipt_id IN ({','.join('?' * len(receipts))})", tuple(receipts)).fetchall()
            chosen = {r["allocation_id"]: r for r in list(rows) + list(fees)}
            keys = sorted(r["posting_key"] for r in chosen.values())
            idempotency_key = "BK-" + _sha(*keys)[:24].upper()
            existing = con.execute("SELECT batch_id FROM posting_batches WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
            if existing is not None:
                return existing["batch_id"]
            batch_id = "PB-" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "-" + idempotency_key[3:9]
            con.execute("INSERT INTO posting_batches (batch_id, idempotency_key, created_at, created_by, status, updated_at) "
                        "VALUES (?, ?, ?, ?, 'IN_PROGRESS', ?)", (batch_id, idempotency_key, _now(), created_by, _now()))
            for allocation in chosen.values():
                # The partial unique index refuses a second live line for one allocation.
                con.execute("INSERT INTO posting_lines (batch_id, allocation_id, posting_key, status, updated_at) "
                            "VALUES (?, ?, ?, 'IN_PROGRESS', ?)", (batch_id, allocation["allocation_id"],
                                                                     allocation["posting_key"], _now()))
                con.execute("UPDATE allocations SET status = 'POSTING', updated_at = ?, version = version + 1 "
                            "WHERE allocation_id = ?", (_now(), allocation["allocation_id"]))
            self._event(con, "Posting batch created", batch_id, f"{len(chosen)} line(s) by {created_by}")
            return batch_id

    def post_batch(self, batch_id: str, erp) -> dict[str, int]:
        """
        Send a batch's in-progress lines to the ERP, one line at a time.

        Each line is marked IN_PROGRESS before the call (intent record).  A
        success or a failure is written back per line; if the ERP succeeded but
        the local update fails, :meth:`sync_with_erp` recovers it from the
        ERP's record of the posting key.
        """
        lines = self.query(
            "SELECT l.line_id, l.posting_key, a.* FROM posting_lines l JOIN allocations a USING (allocation_id) "
            "WHERE l.batch_id = ? AND l.status = 'IN_PROGRESS' "
            "ORDER BY CASE a.kind WHEN 'FEE' THEN 0 WHEN 'CASH' THEN 1 ELSE 2 END, a.receipt_id", (batch_id,))
        receipts = {r["receipt_id"]: r for r in self.query("SELECT * FROM receipts")}
        counts = {"posted": 0, "already_posted": 0, "failed": 0, "unknown": 0}
        for line in lines:
            receipt = receipts.get(line["receipt_id"])
            try:
                if receipt is not None:
                    erp.register_receipt(receipt["receipt_id"], receipt["currency"], receipt["net_cents"])
                result = erp.post(line)
            except Exception as exc:  # noqa: BLE001 - the outcome is unknown: leave IN_PROGRESS for sync_with_erp
                with self.transaction() as con:
                    self._event(con, "Posting outcome unknown", line["allocation_id"], f"{type(exc).__name__}: {exc}")
                counts["unknown"] += 1
                continue
            self._record_line(line["line_id"], line["allocation_id"], result)
            key = "failed" if not result.ok else ("already_posted" if result.duplicate else "posted")
            counts[key] += 1
        self._close_batch(batch_id)
        return counts

    def _record_line(self, line_id: int, allocation_id: str, result) -> None:
        with self.transaction() as con:
            if result.ok:
                con.execute("UPDATE posting_lines SET status = 'POSTED', erp_reference = ?, error = '', "
                            "attempts = attempts + 1, updated_at = ? WHERE line_id = ?", (result.reference, _now(), line_id))
                con.execute("UPDATE allocations SET status = 'POSTED', updated_at = ?, version = version + 1 "
                            "WHERE allocation_id = ?", (_now(), allocation_id))
            else:
                con.execute("UPDATE posting_lines SET status = 'FAILED', error = ?, attempts = attempts + 1, updated_at = ? "
                            "WHERE line_id = ?", (result.error, _now(), line_id))
                con.execute("UPDATE allocations SET status = 'POSTING_FAILED', updated_at = ?, version = version + 1 "
                            "WHERE allocation_id = ?", (_now(), allocation_id))

    def _close_batch(self, batch_id: str) -> None:
        with self.transaction() as con:
            states = [r["status"] for r in con.execute("SELECT status FROM posting_lines WHERE batch_id = ?", (batch_id,))]
            if "IN_PROGRESS" in states:
                status = "IN_PROGRESS"
            elif states and all(s == "POSTED" for s in states):
                status = "POSTED"
            elif states and all(s == "FAILED" for s in states):
                status = "FAILED"
            else:
                status = "PARTIAL"
            con.execute("UPDATE posting_batches SET status = ?, updated_at = ? WHERE batch_id = ?", (status, _now(), batch_id))

    def retry_failed(self, batch_id: str, erp) -> dict[str, int]:
        """Re-send only the failed lines of a batch (successful lines are never re-sent)."""
        with self.transaction() as con:
            failed = con.execute("SELECT line_id, allocation_id FROM posting_lines WHERE batch_id = ? AND status = 'FAILED'",
                                 (batch_id,)).fetchall()
            for row in failed:
                con.execute("UPDATE posting_lines SET status = 'IN_PROGRESS', updated_at = ? WHERE line_id = ?", (_now(), row["line_id"]))
                con.execute("UPDATE allocations SET status = 'POSTING', updated_at = ? WHERE allocation_id = ?",
                            (_now(), row["allocation_id"]))
        return self.post_batch(batch_id, erp)

    def sync_with_erp(self, erp) -> int:
        """Resolve lines left IN_PROGRESS (e.g. the ERP succeeded but the local update did not)."""
        fixed = 0
        stuck = self.query("SELECT line_id, allocation_id, posting_key, batch_id FROM posting_lines WHERE status = 'IN_PROGRESS'")
        for line in stuck:
            from ar_reconciliation.erp.adapter import PostingResult

            record = erp.lookup(line["posting_key"])
            if record is not None:
                self._record_line(line["line_id"], line["allocation_id"],
                                  PostingResult(True, record["reference"], duplicate=True))
            else:
                self._record_line(line["line_id"], line["allocation_id"], PostingResult(
                    False, error="Not found in the ERP after an interrupted posting; safe to retry."))
            fixed += 1
        for batch in {line["batch_id"] for line in stuck}:
            self._close_batch(batch)
        return fixed

    def batches(self) -> list[dict[str, Any]]:
        return self.query(
            "SELECT b.*, COUNT(l.line_id) AS lines, "
            "SUM(CASE WHEN l.status = 'POSTED' THEN 1 ELSE 0 END) AS posted, "
            "SUM(CASE WHEN l.status = 'FAILED' THEN 1 ELSE 0 END) AS failed "
            "FROM posting_batches b LEFT JOIN posting_lines l USING (batch_id) GROUP BY b.batch_id ORDER BY b.created_at DESC")

    def batch_lines(self, batch_id: str) -> list[dict[str, Any]]:
        return self.query(
            "SELECT l.*, a.receipt_id, a.invoice_id, a.kind, a.currency, a.amount_cents FROM posting_lines l "
            "JOIN allocations a USING (allocation_id) WHERE l.batch_id = ? ORDER BY l.line_id", (batch_id,))

    def invoice_posting_lines(self, invoice: str) -> list[dict[str, Any]]:
        """Every posting line of one invoice's allocations, oldest change first."""
        return self.query(
            "SELECT l.batch_id, l.status, l.erp_reference, l.attempts, a.receipt_id, a.kind, a.currency, "
            "a.amount_cents, a.posting_key, l.updated_at FROM posting_lines l JOIN allocations a USING (allocation_id) "
            "WHERE a.invoice_id = ? ORDER BY l.updated_at", (_key(invoice),))


def _matching_status(balance: ReceiptBalance, statuses: list[str], sources: set[str]) -> str:
    if "PROPOSED" in statuses and balance.confirmed + balance.posted == 0:
        return "Pending Review"
    if balance.confirmed + balance.posted == 0:
        return "Unmatched"
    if balance.available > 0:
        return "Partially Matched"
    return "Auto-matched" if sources <= {"ENGINE", "STRUCTURED"} else "Manually Confirmed"


def _posting_status(statuses: list[str]) -> str:
    live = [s for s in statuses if s in RESERVING]
    if not live:
        return "Not Ready"
    if "POSTING" in live:
        return "Posting in Progress"
    if "POSTING_FAILED" in live:
        return "Posting Failed"
    if all(s == "POSTED" for s in live):
        return "Posted"
    if "READY_TO_POST" in live:
        return "Ready to Post"
    return "Not Ready"
