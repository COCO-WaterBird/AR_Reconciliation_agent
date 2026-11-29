"""
Drill-down scope rules (pure pandas, no Streamlit), shared by the pages and tests.

A Management Attention item hands the workbench a structured scope: the
complete ID set, the currency, the batch and the run it came from.  Rows are
selected by exact ID equality within that currency - never by substring or
pattern - and a scope from another run is never applied.
"""

from __future__ import annotations

from typing import Any

import pandas as pd

__all__ = ["scope_rows", "drill_is_current", "bulk_scope", "invoice_tokens"]


def scope_rows(queue: pd.DataFrame, drill: dict[str, Any] | None, id_column: str = "Transaction ID") -> pd.DataFrame:
    """The queue rows of a drill-down: exact IDs, the item's currency."""
    if not drill:
        return queue
    wanted = {str(i) for i in drill.get("ids", [])}
    mask = queue[id_column].astype(str).isin(wanted)
    if drill.get("currency") and drill["currency"] != "All":
        mask &= queue["Currency"] == drill["currency"]
    return queue[mask]


def drill_is_current(drill: dict[str, Any] | None, run_marker: str) -> bool:
    """A scope belongs to exactly one loaded run (batch + run time)."""
    return bool(drill) and drill.get("run_marker") == run_marker


def bulk_scope(visible: pd.DataFrame, model_errors: set[str]) -> tuple[list[str], list[str]]:
    """
    What the bulk actions may touch: only the rows shown, with the original
    state rules - not yet analysed (Analyze Pending) or analysed with the
    deterministic fallback after a model error (Re-run Failed); approved rows
    are never included.
    """
    open_rows = visible[visible["Review Status"] != "Approved"]
    pending = list(open_rows.loc[open_rows["AI Investigation"] == "Not Analyzed", "Transaction ID"])
    failed = sorted(set(model_errors) & set(open_rows["Transaction ID"]))
    return pending, failed


def invoice_tokens(text: Any) -> set[str]:
    """Exact invoice tokens of a comma/semicolon separated cell ("INV-1: 100.00; INV-2" -> {INV-1, INV-2})."""
    return {t.strip().split(":")[0].strip().upper() for t in str(text or "").replace(";", ",").split(",") if t.strip()}
