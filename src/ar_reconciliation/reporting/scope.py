"""
What a run covers: the batch period, the AR snapshot date, and scope checks.

* **Batch period** - the first and last bank Value Date in the run.
* **AR as-of** - the date of the ERP open-AR snapshot.  It is read from the
  AR file only (a snapshot / as-of / extract date column with one value).
  When the file carries no such date it is reported as **Not verified**; the
  bank dates and today's date are never presented as the ERP as-of.
* **Scope warnings** - known inconsistencies between the two files, for
  example an AR snapshot taken before the last receipt, or invoices dated
  after the receipt period.  They are shown, not silently ignored; they do
  not stop the run, because the controls only prove the batch ties
  internally, not that the files describe the same moment.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

import pandas as pd

__all__ = ["AR_AS_OF_COLUMNS", "BatchScope", "batch_scope", "NOT_VERIFIED"]

#: AR columns accepted as the snapshot date, in order of preference.
AR_AS_OF_COLUMNS = ("AR Snapshot Date", "Snapshot Date", "As-of Date", "As Of Date", "Extract Date")
NOT_VERIFIED = "Not verified"


@dataclass
class BatchScope:
    period_start: date | None = None
    period_end: date | None = None
    ar_as_of: date | None = None
    ar_as_of_basis: str = ""
    warnings: list[str] = field(default_factory=list)

    @property
    def period_text(self) -> str:
        if self.period_start is None:
            return "Not available (no bank value dates)"
        if self.period_start == self.period_end:
            return f"{self.period_start}"
        return f"{self.period_start} to {self.period_end}"

    @property
    def ar_as_of_text(self) -> str:
        return str(self.ar_as_of) if self.ar_as_of else NOT_VERIFIED


def _dates(frame: pd.DataFrame, column: str) -> pd.Series:
    if frame is None or frame.empty or column not in frame.columns:
        return pd.Series(dtype="datetime64[ns]")
    return pd.to_datetime(frame[column], errors="coerce").dropna()


def batch_scope(bank: pd.DataFrame | None, ar: pd.DataFrame | None) -> BatchScope:
    scope = BatchScope()
    values = _dates(bank, "Value Date")
    if not values.empty:
        scope.period_start, scope.period_end = values.min().date(), values.max().date()

    column = next((c for c in AR_AS_OF_COLUMNS if ar is not None and c in ar.columns), None)
    if column is None:
        scope.ar_as_of_basis = (f"{NOT_VERIFIED}: the AR file has no snapshot date column "
                                f"({', '.join(AR_AS_OF_COLUMNS[:2])}, ...). Confirm the ERP extract date.")
    else:
        snapshot = _dates(ar, column).dt.date.unique()
        if len(snapshot) == 1:
            scope.ar_as_of = snapshot[0]
            scope.ar_as_of_basis = f"From the AR file ({column})"
        elif len(snapshot) == 0:
            scope.ar_as_of_basis = f"{NOT_VERIFIED}: the AR column '{column}' has no readable date."
        else:
            scope.ar_as_of_basis = f"{NOT_VERIFIED}: the AR column '{column}' holds {len(snapshot)} different dates."
            scope.warnings.append(f"The AR file mixes {len(snapshot)} snapshot dates in '{column}'; "
                                  "it may combine several ERP extracts.")

    if scope.ar_as_of and scope.period_end and scope.ar_as_of < scope.period_end:
        scope.warnings.append(
            f"The AR snapshot ({scope.ar_as_of}) is older than the last receipt ({scope.period_end}); "
            "invoices raised after the snapshot are missing, so later receipts may not find their invoice.")
    if scope.period_end is not None:
        late = _dates(ar, "Invoice Date")
        late = late[late.dt.date > scope.period_end]
        if not late.empty:
            scope.warnings.append(
                f"{len(late)} AR invoice(s) are dated after the receipt period ends ({scope.period_end}); "
                "check that the AR snapshot belongs to this batch.")
    return scope
