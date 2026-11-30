"""
Report sheets as a materialized view, generated on demand.

The business sheets (receipts, AR, review decisions, Approval Records, Audit
Trail, deductions, ...) are the system of record and are written immediately
by every operation.  The nine report sheets (Executive Dashboard ... Report
Metadata) are a view derived from them.  Rebuilding that view on every write
cost several seconds per decision, so a business write now *invalidates* the
view instead:

* the report sheets are removed in the same atomic write, and
* a ``Report Status`` sheet is put first, saying the report is not current.

A stale report therefore never stays in the workbook looking current.  The
view is rebuilt by :func:`ensure_report` when a report is actually needed: at
the end of a reconciliation run, at the end of a CLI command, and when the
UI prepares the Excel download.  The rebuild works on a copy and replaces the
workbook only if no business write happened in the meantime.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path

REPORT_STATUS_SHEET = "Report Status"

__all__ = ["REPORT_STATUS_SHEET", "ReportConflictError", "invalidate_report", "report_is_current",
           "ensure_report"]


class ReportConflictError(RuntimeError):
    """The workbook changed while its report was being generated."""


def _view_sheets() -> set[str]:
    from ar_reconciliation.io.report_views import LEGACY_VIEW_SHEETS, REPORT_SHEETS

    return set(REPORT_SHEETS) | set(LEGACY_VIEW_SHEETS)


def invalidate_report(workbook) -> None:
    """
    Mark an open openpyxl workbook's report as out of date (no save here).

    Called by the business writers on the workbook they are about to save, so
    the data change and the invalidation land in the same atomic write.
    """
    for name in _view_sheets() | {REPORT_STATUS_SHEET}:
        if name in workbook.sheetnames:
            del workbook[name]
    sheet = workbook.create_sheet(REPORT_STATUS_SHEET, 0)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    rows = [
        ("Report status", "OUT OF DATE - report sheets not generated for the current data"),
        ("Data changed at", stamp),
        ("Business data", "Current. The data, review, approval, audit and deduction sheets in this "
                          "workbook reflect every recorded operation."),
        ("Report sheets", "Removed until regenerated, so no outdated report can be read as current. "
                          "They are rebuilt by 'Download Excel Package' in the review UI and at the end of "
                          "every reconciliation run and CLI command."),
    ]
    for row in rows:
        sheet.append(list(row))
    sheet.column_dimensions["A"].width = 22
    sheet.column_dimensions["B"].width = 110
    sheet.sheet_properties.tabColor = "FFC00000"
    for ws in workbook.worksheets:
        ws.sheet_view.tabSelected = ws.title == REPORT_STATUS_SHEET
    workbook.active = 0


def report_is_current(path: Path) -> bool:
    """True when the workbook holds report sheets generated after the last business write."""
    from openpyxl import load_workbook

    from ar_reconciliation.reporting.excel_exporter import DASHBOARD

    workbook = load_workbook(Path(path), read_only=True)
    try:
        names = set(workbook.sheetnames)
    finally:
        workbook.close()
    return REPORT_STATUS_SHEET not in names and DASHBOARD in names


def _signature(path: Path) -> tuple[int, int]:
    stat = path.stat()
    return stat.st_mtime_ns, stat.st_size


def ensure_report(path: Path) -> bool:
    """
    Make sure the workbook's report sheets reflect its current business data.

    Returns ``True`` when the report was (re)generated, ``False`` when it was
    already current (repeated downloads reuse it).  The report is built on a
    copy taken from one snapshot of the workbook; the copy replaces the
    workbook only if the workbook is unchanged since the snapshot, so a
    business write made meanwhile is never overwritten and a report is never
    labeled current for data it does not contain.  On any failure the
    workbook is left exactly as it was (still marked out of date).
    """
    path = Path(path)
    if not path.exists() or report_is_current(path):
        return False
    from ar_reconciliation.io.report_views import refresh_report_views

    before = _signature(path)
    handle, temp_name = tempfile.mkstemp(prefix=f".{path.stem}.report.", suffix=".xlsx", dir=path.parent)
    os.close(handle)
    temp = Path(temp_name)
    try:
        shutil.copy2(path, temp)
        if _signature(path) != before:
            raise ReportConflictError(f"{path.name} changed while its report was being prepared; try again.")
        refresh_report_views(temp)
        if _signature(path) != before:
            raise ReportConflictError(f"{path.name} changed while its report was being generated; try again.")
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()
    return True
