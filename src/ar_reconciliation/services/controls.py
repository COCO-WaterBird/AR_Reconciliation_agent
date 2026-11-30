"""
Reconciliation controls.

Three checks, each of which can actually fail:

1. **Cash control** (bank side).  Every receipt's gross amount must land in
   exactly one place::

       gross receipt == applied to AR
                      + unapplied cash (overpayment kept on account)
                      + fee / rounding adjustment
                      + held for review (not applied at all)
                      + already reconciled in the source (skipped)

   The applied, unapplied and adjustment amounts are stated by the matching
   branch that produced them, and the held amount by the routing step, so
   none of them is derived as "whatever is left".  The check is made per
   receipt, and a receipt that does not tie is named.

2. **Applied cash agreement** (bank vs AR).  The cash the bank side says it
   applied must equal what the AR side received.

3. **AR roll-forward**.  For every AR row::

       open amount before the run - applied cash - approved non-cash adjustments
           == open amount remaining

   The remaining balance is the engine's own working balance, which is
   reduced independently of the cumulative applied column, so an invoice
   that was applied beyond its open amount breaks this check.  Approved
   adjustments (early-payment discounts and customer deductions, decision
   E1) are non-cash: they reduce AR but never enter the cash control.

All three checks are also made **per currency**: a USD receipt can only be
explained by USD AR.  The all-currency totals are shown for completeness,
but the run is only final when every currency balances.

Money is compared in integer cents throughout.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd

from ar_reconciliation.core.primitives import cents_to_money, money_to_cents, normalize_text
from ar_reconciliation.core.schema import (
    OUT_LEDGER_RESERVED_COL,
    OUT_SETTLEMENT_FEE_COL,
    AR_INVOICE_COL,
    AR_OPEN_AMOUNT_COL,
    BANK_ADJUSTMENT_AMOUNT_COL,
    BANK_GROSS_AMOUNT_COL,
    BANK_APPLIED_AMOUNT_TOTAL_COL,
    BANK_HELD_AMOUNT_COL,
    BANK_STATUS_COL,
    BANK_TRANSACTION_ID_COL,
    BANK_UNAPPLIED_AMOUNT_COL,
    OUT_APPLIED_AMOUNT_COL,
    OUT_APPROVED_ADJUSTMENT_COL,
)

#: Currency columns on the two sides (the source column names).
_BANK_CURRENCY_COL = "Currency"
_AR_CURRENCY_COL = "Currency"

__all__ = [
    "SOURCE_RECONCILED_BANK_STATUSES",
    "ControlResult",
    "is_source_reconciled",
    "compute_controls",
    "compute_output_controls",
    "summary_rows",
    "control_break_rows",
]

#: Bank statuses meaning the receipt was already reconciled before this run.
#: Such a receipt is skipped by the engine and accounted for as "skipped".
SOURCE_RECONCILED_BANK_STATUSES = frozenset({"reconciled", "matched", "closed"})


def is_source_reconciled(status: object) -> bool:
    return normalize_text(status).lower() in SOURCE_RECONCILED_BANK_STATUSES


def _cents(series: pd.Series) -> pd.Series:
    return series.apply(money_to_cents).astype("int64")


@dataclass
class ControlResult:
    """The outcome of the three controls, in integer cents."""

    # Cash control
    receipts_gross_cents: int = 0
    applied_cents: int = 0
    unapplied_cents: int = 0
    adjustment_cents: int = 0
    held_cents: int = 0
    skipped_cents: int = 0
    cash_difference_cents: int = 0
    cash_breaks: list[str] = field(default_factory=list)
    unreadable_receipts: int = 0

    # Bank vs AR applied cash
    ar_applied_cents: int = 0
    applied_difference_cents: int = 0

    # AR roll-forward
    ar_opening_cents: int = 0
    ar_adjustment_cents: int = 0
    ar_remaining_cents: int = 0
    rollforward_difference_cents: int = 0
    rollforward_breaks: list[str] = field(default_factory=list)

    # The same controls for each currency on its own.
    by_currency: dict[str, "ControlResult"] = field(default_factory=dict)

    @property
    def balanced(self) -> bool:
        return (
            self.cash_difference_cents == 0
            and not self.cash_breaks
            and self.applied_difference_cents == 0
            and self.rollforward_difference_cents == 0
            and not self.rollforward_breaks
            and all(c.balanced for c in self.by_currency.values())
        )

    @property
    def run_status(self) -> str:
        """FINAL when every control ties, otherwise FAILED."""
        return "FINAL" if self.balanced else "FAILED"

    def describe_breaks(self) -> str:
        """A one-paragraph explanation of what does not tie."""
        parts: list[str] = []
        if self.cash_difference_cents or self.cash_breaks:
            parts.append(
                f"Cash control difference {cents_to_money(self.cash_difference_cents):,.2f}"
                + (
                    f" (receipts not tying: {', '.join(self.cash_breaks[:10])})"
                    if self.cash_breaks
                    else ""
                )
            )
        if self.applied_difference_cents:
            parts.append(
                f"Bank applied {cents_to_money(self.applied_cents):,.2f} vs AR applied "
                f"{cents_to_money(self.ar_applied_cents):,.2f}"
            )
        if self.rollforward_difference_cents or self.rollforward_breaks:
            parts.append(
                f"AR roll-forward difference "
                f"{cents_to_money(self.rollforward_difference_cents):,.2f}"
                + (
                    f" (AR rows not tying: {', '.join(self.rollforward_breaks[:10])})"
                    if self.rollforward_breaks
                    else ""
                )
            )
        for currency, sub in self.by_currency.items():
            if sub.applied_difference_cents:
                parts.append(
                    f"{currency}: bank applied {cents_to_money(sub.applied_cents):,.2f} vs AR "
                    f"applied {cents_to_money(sub.ar_applied_cents):,.2f}"
                )
        return "; ".join(parts)


def compute_controls(
    ar_df: pd.DataFrame,
    bank_df: pd.DataFrame,
    invoice_col: str = "Invoice Number",
) -> ControlResult:
    """
    Run the three controls over the engine's working frames.

    Expects the working columns ``__gross_amount_cents`` on the bank frame and
    ``__ar_original_open_cents`` / ``__ar_open_amount_cents`` on the AR frame.
    ``__ar_adjustment_cents`` (approved non-cash adjustments) is optional.
    """
    result = _compute(ar_df, bank_df, invoice_col)
    if _BANK_CURRENCY_COL in bank_df.columns and _AR_CURRENCY_COL in ar_df.columns:
        bank_currency = bank_df[_BANK_CURRENCY_COL].apply(lambda v: normalize_text(v).upper())
        ar_currency = ar_df[_AR_CURRENCY_COL].apply(lambda v: normalize_text(v).upper())
        for currency in sorted((set(bank_currency) | set(ar_currency)) - {""}):
            result.by_currency[currency] = _compute(
                ar_df.loc[ar_currency == currency],
                bank_df.loc[bank_currency == currency],
                invoice_col,
            )
    return result


def _compute(ar_df: pd.DataFrame, bank_df: pd.DataFrame, invoice_col: str) -> ControlResult:
    result = ControlResult()

    # --- 1. Cash control ------------------------------------------------
    gross = bank_df["__gross_amount_cents"].astype("int64")
    applied = _cents(bank_df[BANK_APPLIED_AMOUNT_TOTAL_COL])
    unapplied = _cents(bank_df[BANK_UNAPPLIED_AMOUNT_COL])
    adjustment = _cents(bank_df[BANK_ADJUSTMENT_AMOUNT_COL])
    held = _cents(bank_df[BANK_HELD_AMOUNT_COL])
    skipped_mask = bank_df[BANK_STATUS_COL].apply(is_source_reconciled)
    skipped = gross.where(skipped_mask, 0)

    accounted = applied + unapplied + adjustment + held + skipped
    row_difference = gross - accounted

    result.receipts_gross_cents = int(gross.sum())
    result.applied_cents = int(applied.sum())
    result.unapplied_cents = int(unapplied.sum())
    result.adjustment_cents = int(adjustment.sum())
    result.held_cents = int(held.sum())
    result.skipped_cents = int(skipped.sum())
    result.cash_difference_cents = int(row_difference.sum())
    result.cash_breaks = [
        normalize_text(txn)
        for txn in bank_df.loc[row_difference != 0, BANK_TRANSACTION_ID_COL]
    ]
    if "__dq_reason" in bank_df.columns:
        result.unreadable_receipts = int(
            bank_df["__dq_reason"].astype(object).fillna("").astype(str).str.contains("not a readable amount").sum()
        )

    # --- 2. Bank vs AR applied cash --------------------------------------
    ar_applied = _cents(ar_df[OUT_APPLIED_AMOUNT_COL])
    result.ar_applied_cents = int(ar_applied.sum())
    result.applied_difference_cents = result.applied_cents - result.ar_applied_cents

    # --- 3. AR roll-forward ----------------------------------------------
    opening = ar_df["__ar_original_open_cents"].astype("int64")
    remaining = ar_df["__ar_open_amount_cents"].astype("int64")
    if "__ar_adjustment_cents" in ar_df.columns:
        adjustments = ar_df["__ar_adjustment_cents"].astype("int64")
    else:
        adjustments = pd.Series(0, index=ar_df.index, dtype="int64")
    ar_row_difference = opening - ar_applied - adjustments - remaining

    result.ar_opening_cents = int(opening.sum())
    result.ar_adjustment_cents = int(adjustments.sum())
    result.ar_remaining_cents = int(remaining.sum())
    result.rollforward_difference_cents = int(ar_row_difference.sum())
    result.rollforward_breaks = [
        normalize_text(inv) for inv in ar_df.loc[ar_row_difference != 0, invoice_col]
    ]

    return result


def compute_output_controls(ar_df: pd.DataFrame, bank_df: pd.DataFrame) -> ControlResult:
    """
    Run the same controls on the frames as they appear in the result workbook.

    Used after ``--apply-approved``, when the engine's working columns are no
    longer available.  They are rebuilt from the output columns:

      * gross cents from ``Gross Receipt Amount`` (an unreadable cell counts
        as 0, as it did in the engine run);
      * opening AR from the untouched source ``Open Amount``;
      * approved non-cash adjustments from ``Approved Adjustment Amount``;
      * remaining AR as opening minus applied minus adjustments, floored at
        zero for an invoice that received cash or an adjustment.  An invoice
        applied beyond its open amount therefore breaks the roll-forward.
    """
    from ar_reconciliation.io.integrity import parse_money_column

    bank = bank_df.copy()
    ar = ar_df.copy()
    for column in (
        BANK_UNAPPLIED_AMOUNT_COL,
        BANK_ADJUSTMENT_AMOUNT_COL,
        BANK_HELD_AMOUNT_COL,
    ):
        if column not in bank.columns:
            bank[column] = ""
        bank[column] = bank[column].astype(object).fillna("")
    bank[BANK_APPLIED_AMOUNT_TOTAL_COL] = bank[BANK_APPLIED_AMOUNT_TOTAL_COL].astype(object).fillna("")
    bank["__gross_amount_cents"], _ = parse_money_column(bank, BANK_GROSS_AMOUNT_COL)
    # Optional columns, absent unless a ledger / settlements were used:
    #   + a recognised settlement fee (gross = bank amount + fee);
    #   - the amount earlier runs already reserved (business ledger), which this
    #     run's receipt and invoice figures exclude.
    if OUT_SETTLEMENT_FEE_COL in bank.columns:
        bank["__gross_amount_cents"] = bank["__gross_amount_cents"] + _cents(bank[OUT_SETTLEMENT_FEE_COL].astype(object).fillna(""))
    if OUT_LEDGER_RESERVED_COL in bank.columns:
        bank["__gross_amount_cents"] = bank["__gross_amount_cents"] - _cents(bank[OUT_LEDGER_RESERVED_COL].astype(object).fillna(""))

    ar[OUT_APPLIED_AMOUNT_COL] = ar[OUT_APPLIED_AMOUNT_COL].astype(object).fillna("")
    opening, _ = parse_money_column(ar, AR_OPEN_AMOUNT_COL)
    if OUT_LEDGER_RESERVED_COL in ar.columns:
        opening = opening - _cents(ar[OUT_LEDGER_RESERVED_COL].astype(object).fillna(""))
    applied = _cents(ar[OUT_APPLIED_AMOUNT_COL])
    if OUT_APPROVED_ADJUSTMENT_COL in ar.columns:
        adjusted = _cents(ar[OUT_APPROVED_ADJUSTMENT_COL].astype(object).fillna(""))
    else:
        adjusted = pd.Series(0, index=ar.index, dtype="int64")
    ar["__ar_original_open_cents"] = opening
    ar["__ar_adjustment_cents"] = adjusted
    reduced = opening - applied - adjusted
    ar["__ar_open_amount_cents"] = reduced.where(
        (applied == 0) & (adjusted == 0), reduced.clip(lower=0)
    )
    return compute_controls(ar, bank, invoice_col=AR_INVOICE_COL)


def summary_rows(controls: ControlResult) -> list[list[object]]:
    """
    The control lines shown on the Summary sheet, as [metric, value] pairs.

    Amounts are shown per currency only: there is no FX rate, rate date or
    reporting currency, so an all-currency amount total would be meaningless
    (e.g. USD 1,300 + CAD 1,300 is not 2,600 of anything).  Counts may be
    combined.
    """
    m = cents_to_money
    rows: list[list[object]] = [
        ["Run Status", controls.run_status],
        ["Receipts with unreadable amounts (excluded)", controls.unreadable_receipts],
        ["Currencies (amounts are never added across currencies)", ", ".join(controls.by_currency) or "None"],
    ]
    for currency, sub in controls.by_currency.items():
        rows.extend(
            [
                [f"{currency} CASH CONTROL", ""],
                [f"{currency} receipts (gross)", m(sub.receipts_gross_cents)],
                [f"{currency} applied to AR", m(sub.applied_cents)],
                [f"{currency} unapplied cash (on account)", m(sub.unapplied_cents)],
                [f"{currency} fee / rounding adjustments", m(sub.adjustment_cents)],
                [f"{currency} held for review (not applied)", m(sub.held_cents)],
                [f"{currency} already reconciled in source (skipped)", m(sub.skipped_cents)],
                [f"{currency} cash control difference", m(sub.cash_difference_cents)],
                [f"{currency} bank vs AR applied difference", m(sub.applied_difference_cents)],
                [f"{currency} AR ROLL-FORWARD", ""],
                [f"{currency} open AR before this run", m(sub.ar_opening_cents)],
                [f"{currency} less: applied in this run", m(sub.ar_applied_cents)],
                [f"{currency} less: approved non-cash adjustments", m(sub.ar_adjustment_cents)],
                [f"{currency} open AR remaining", m(sub.ar_remaining_cents)],
                [f"{currency} AR roll-forward difference", m(sub.rollforward_difference_cents)],
            ]
        )
    return rows


def control_break_rows(controls: ControlResult) -> pd.DataFrame:
    """The diagnostic rows written when a control fails (the Control Breaks sheet)."""
    rows: list[dict[str, object]] = []
    for txn in controls.cash_breaks:
        rows.append({"Control": "Cash control", "Item": txn,
                     "Detail": "Gross receipt does not equal its applied, unapplied, adjusted, "
                               "held and skipped amounts"})
    for invoice in controls.rollforward_breaks:
        rows.append({"Control": "AR roll-forward", "Item": invoice,
                     "Detail": "Opening - applied - adjustments does not equal the remaining balance"})
    if controls.applied_difference_cents:
        rows.append({"Control": "Bank vs AR applied", "Item": "All currencies",
                     "Detail": controls.describe_breaks()})
    for currency, sub in controls.by_currency.items():
        if not sub.balanced:
            rows.append({"Control": f"{currency} controls", "Item": currency,
                         "Detail": sub.describe_breaks() or "Totals do not tie"})
    if not rows:
        rows.append({"Control": "All", "Item": "", "Detail": "All controls balance"})
    return pd.DataFrame(rows, columns=["Control", "Item", "Detail"])
