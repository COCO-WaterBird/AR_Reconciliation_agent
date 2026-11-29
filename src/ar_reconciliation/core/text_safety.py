"""
Keeping user-controlled text from becoming a spreadsheet formula.

Memos, customer names, emails and remittance text are user-controlled.  A
cell that starts with ``=`` (and, in a CSV opened by a spreadsheet, ``+``,
``-``, ``@``, tab or carriage return) can execute as a formula.

* :func:`neutralize_formula_cells` - for workbooks.  The project never writes
  formulas (every figure is computed in Python), so any formula cell is text
  that arrived through pandas/openpyxl; it is turned back into plain text.
* :func:`csv_safe` - for CSV extracts.  Text cells with a dangerous first
  character get a leading apostrophe.  Numeric columns are untouched, and
  text that is a plain number (``-1,234.56``) keeps its value, so negative
  amounts keep their meaning.
"""

from __future__ import annotations

import re

import pandas as pd

__all__ = ["neutralize_formula_cells", "csv_safe", "safe_text"]

_DANGEROUS = ("=", "+", "-", "@", "\t", "\r")
_PLAIN_NUMBER = re.compile(r"^[+-]?(\d{1,3}(,\d{3})+|\d+)(\.\d+)?%?$")


def neutralize_formula_cells(workbook) -> int:
    """Turn every formula cell of an openpyxl workbook into plain text; returns the count."""
    changed = 0
    for ws in workbook.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    cell.value = str(cell.value)
                    cell.data_type = "s"
                    changed += 1
    return changed


def safe_text(value: object) -> object:
    """One CSV cell: text starting with a formula character is prefixed with an apostrophe."""
    if not isinstance(value, str) or not value or not value.startswith(_DANGEROUS):
        return value
    if _PLAIN_NUMBER.match(value.strip()):
        return value
    return "'" + value


def csv_safe(frame: pd.DataFrame) -> pd.DataFrame:
    """A copy of ``frame`` whose text cells cannot execute when the CSV is opened."""
    out = frame.copy()
    for column in out.columns:
        if pd.api.types.is_numeric_dtype(out[column]) or pd.api.types.is_datetime64_any_dtype(out[column]):
            continue
        out[column] = out[column].map(safe_text)
    out.columns = [safe_text(c) if isinstance(c, str) else c for c in out.columns]
    return out
