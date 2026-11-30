"""
Payment Settlements: gross-to-net evidence from a payment channel.

A card processor, ACH or wire settles a customer payment net of its fee:

    Gross Customer Payment 10,000.00 - Processing Fee 290.00 = Net Settlement 9,710.00

The bank statement shows 9,710.00.  Without evidence that is a 290.00 short
payment.  With a settlement record the fee can be *recognised* - and AR
cleared at gross - but only when all of these hold (otherwise the receipt goes
to review with the reason, and nothing is assumed):

* the settlement links to exactly one bank receipt (bank transaction ID or
  payment reference) and is the only settlement for it - a payout combining
  several customer payments is not split automatically;
* gross - fee = net, the net equals the bank amount, and the currencies agree;
* the fee is borne by the company (``fee_responsibility`` COMPANY);
* an evidence reference is given when the policy requires one;
* the fee is within the channel's policy (rules_config.json ``fees``): a
  maximum percentage of gross and a maximum amount per currency.

Being within tolerance is necessary, never sufficient.  The AI never sets a
fee, a tolerance or a write-off; the policy is configuration with a version.
A recognised fee is a separate amount (``Recognized Settlement Fee``); the
bank amount and the invoices are never changed.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pandas as pd

from ar_reconciliation.core.primitives import normalize_key, normalize_text
from ar_reconciliation.core.schema import OUT_SETTLEMENT_FEE_COL

__all__ = ["apply_settlements", "SETTLEMENT_COLUMNS"]

SETTLEMENT_COLUMNS = ["Settlement ID", "Payment Channel", "Fee Type", "Fee Decision"]


def _money(cents: int) -> str:
    return f"{cents / 100:,.2f}"


def _decide(line: pd.Series, bank: pd.Series | None, lines_for_receipt: int, policy: dict[str, Any],
            evidence_required: bool) -> tuple[bool, str]:
    gross, fee, net = int(line["gross_amount_cents"]), int(line["fee_amount_cents"]), int(line["net_amount_cents"])
    currency = normalize_key(line.get("currency", ""))
    if bank is None:
        return False, "No bank receipt matches the settlement's bank transaction ID or payment reference."
    if lines_for_receipt > 1:
        return False, (f"{lines_for_receipt} settlement payments arrived in one bank receipt; a combined payout is "
                       "not split automatically.")
    if gross - fee != net:
        return False, f"Gross {_money(gross)} - fee {_money(fee)} does not equal net {_money(net)}."
    if fee <= 0:
        return False, "No fee stated."
    if normalize_key(bank.get("__currency_key", "")) != currency:
        return False, f"Settlement currency {currency} differs from the bank receipt."
    bank_gross, bank_fee = int(bank["__gross_amount_cents"]), int(bank["__bank_fee_cents"])
    if bank_fee:
        return False, "The bank statement already shows a fee for this receipt; the settlement is not applied twice."
    if bank_gross != net:
        return False, f"Settlement net {_money(net)} differs from the bank amount {_money(bank_gross)} (unexplained difference)."
    responsibility = normalize_key(line.get("fee_responsibility", "")) or "UNSPECIFIED"
    if responsibility != "COMPANY":
        return False, f"Fee responsibility is {responsibility}; only a company-borne fee clears AR at gross."
    if evidence_required and not normalize_text(line.get("evidence_reference", "")):
        return False, "No supporting evidence reference for the fee."
    if not policy:
        return False, f"No fee policy for channel '{normalize_text(line.get('payment_channel', '')) or 'unspecified'}'."
    pct = Decimal(fee) * 100 / Decimal(gross)
    if pct > Decimal(str(policy.get("max_pct", 0))):
        return False, f"Fee {pct:.2f}% of gross exceeds the {policy.get('max_pct')}% policy limit."
    limits = policy.get("max_amount", {})
    limit = limits.get(currency)
    if limit is None:
        return False, f"No fee limit configured for {currency}."
    if fee > int(Decimal(str(limit)) * 100):
        return False, f"Fee {_money(fee)} exceeds the {currency} {limit:,} policy limit."
    return True, (f"Recognised: {policy.get('fee_type', 'Fee')} {_money(fee)} ({pct:.2f}% of gross; limits "
                  f"{policy.get('max_pct')}% and {currency} {limit:,}); evidence {normalize_text(line.get('evidence_reference', ''))}.")


def apply_settlements(bank_df: pd.DataFrame, settlements: pd.DataFrame, rules: dict[str, Any]
                      ) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    """
    Apply recognised settlement fees to the prepared bank frame.

    A recognised fee raises the receipt's working gross to the settlement gross
    (``__gross_amount_cents``) with the fee in ``__bank_fee_cents``, so the
    engine's existing gross / fee / net logic clears AR at gross.  An
    unrecognised one marks the receipt for review (``__settlement_review``),
    so the net amount is never matched to a different invoice by amount.
    """
    bank_df = bank_df.copy()
    for column in SETTLEMENT_COLUMNS:
        if column not in bank_df.columns:
            bank_df[column] = pd.Series([""] * len(bank_df), index=bank_df.index, dtype=object)
    if OUT_SETTLEMENT_FEE_COL not in bank_df.columns:
        bank_df[OUT_SETTLEMENT_FEE_COL] = 0.0
    bank_df["__settlement_review"] = ""
    fees = rules.get("fees", {})
    channels = {normalize_key(k): v for k, v in fees.get("channels", {}).items()}
    by_txn = {normalize_key(t): i for i, t in bank_df["Bank Transaction ID"].items()}
    by_ref = {}
    if "Bank Reference" in bank_df.columns:
        by_ref = {normalize_key(r): i for i, r in bank_df["Bank Reference"].items() if normalize_key(r)}

    def locate(line: pd.Series) -> Any:
        txn = normalize_key(line.get("bank_transaction_id", ""))
        if txn and txn in by_txn:
            return by_txn[txn]
        ref = normalize_key(line.get("payment_reference", ""))
        return by_ref.get(ref) if ref else None

    located = [(line, locate(line)) for _, line in settlements.iterrows()]
    per_receipt: dict[Any, int] = {}
    for _, index in located:
        if index is not None:
            per_receipt[index] = per_receipt.get(index, 0) + 1

    rows: list[dict[str, Any]] = []
    for line, index in located:
        bank = bank_df.loc[index] if index is not None else None
        channel = normalize_key(line.get("payment_channel", ""))
        policy = channels.get(channel, {})
        ok, decision = _decide(line, bank, per_receipt.get(index, 0), policy, bool(fees.get("evidence_required", True)))
        fee = int(line["fee_amount_cents"])
        if index is not None:
            bank_df.at[index, "Settlement ID"] = normalize_text(line["settlement_id"])
            bank_df.at[index, "Payment Channel"] = channel
            bank_df.at[index, "Fee Type"] = policy.get("fee_type", "")
            bank_df.at[index, "Fee Decision"] = decision if ok else f"Review: {decision}"
            if ok:
                bank_df.at[index, "__gross_amount_cents"] = int(line["gross_amount_cents"])
                bank_df.at[index, "__bank_fee_cents"] = fee
                bank_df.at[index, OUT_SETTLEMENT_FEE_COL] = fee / 100
            else:
                bank_df.at[index, "__settlement_review"] = (
                    f"Payment settlement {normalize_text(line['settlement_id'])}: {decision} The fee is not recognised; "
                    "the receipt is not matched by amount until a reviewer decides.")
        rows.append({
            "Settlement ID": normalize_text(line["settlement_id"]),
            "Bank Transaction ID": normalize_text(bank["Bank Transaction ID"]) if bank is not None else "",
            "Payment Channel": channel, "Fee Type": policy.get("fee_type", ""),
            "Currency": normalize_key(line.get("currency", "")),
            "Gross Payment": int(line["gross_amount_cents"]) / 100, "Fee": fee / 100,
            "Net Settlement": int(line["net_amount_cents"]) / 100,
            "Fee Responsibility": normalize_key(line.get("fee_responsibility", "")),
            "Evidence Reference": normalize_text(line.get("evidence_reference", "")),
            "Decision": "Recognised" if ok else "Review", "Reason": decision,
            "Rule Version": str(rules.get("version", "")),
        })
    return bank_df, rows
