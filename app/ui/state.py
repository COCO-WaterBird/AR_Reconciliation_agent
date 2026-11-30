"""
Session state: the work a user has done survives page navigation.

Everything lives in ``st.session_state`` for the browser session: the
workspace folder (result workbook, document store, business ledger and mock
ERP), the current run's metadata, the reviewer name, the selected
transaction and the workbench filters.  Nothing here is financial state;
balances and decisions are always read back from the workbook and the ledger
through :mod:`app.ui.services`.

The workspace is persistent (``data/workspace`` or ``AR_UI_WORKSPACE``), so
runs, allocations and postings survive a restart; ``AR_UI_WORKSPACE=temp``
gives every session a private temporary folder, as before.  This is a
single-user demo: sessions sharing the persistent workspace share its state.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import streamlit as st

_DEFAULTS: dict[str, Any] = {
    "run": None,               # metadata of the current reconciliation run
    "data_source": "Use Demo Data",
    "reviewer": "",
    "role": "AR Analyst",          # simulated demo role (not authentication)
    "use_llm": False,
    "selected_txn": None,
    "queue_order": [],         # the workbench's current ordering, for previous / next
    "wb_filters": {},
    "busy": False,
    "run_history": [],
    "flash": None,
}


def _workspace_folder() -> Path:
    setting = os.environ.get("AR_UI_WORKSPACE", "")
    if setting.lower() == "temp":
        return Path(tempfile.mkdtemp(prefix="ar_review_"))
    if setting:
        folder = Path(setting)
    else:
        from ar_reconciliation.config import PROJECT_ROOT

        folder = PROJECT_ROOT / "data" / "workspace"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def init() -> None:
    if "workspace" not in st.session_state:
        st.session_state.workspace = _workspace_folder()
    for key, value in _DEFAULTS.items():
        if key not in st.session_state:
            st.session_state[key] = value if not isinstance(value, (list, dict)) else type(value)(value)
    if st.session_state.run is None:
        # After a restart: pick up the last run of the persistent workspace.
        folder = st.session_state.workspace
        saved = folder / "current_run.json"
        if saved.exists() and (folder / "Reconciliation_Result.xlsx").exists():
            try:
                st.session_state.run = json.loads(saved.read_text(encoding="utf-8"))
            except ValueError:
                pass


def save_run(info: dict) -> None:
    (workspace() / "current_run.json").write_text(json.dumps(info, indent=2), encoding="utf-8")


def workspace() -> Path:
    init()
    return st.session_state.workspace


def result_path() -> Path:
    return workspace() / "Reconciliation_Result.xlsx"


def evidence_dir() -> Path:
    return workspace() / "evidence"


def has_run() -> bool:
    return bool(st.session_state.get("run")) and result_path().exists()


def reset_workspace() -> None:
    """Delete the workspace: result, documents, business ledger and mock ERP."""
    shutil.rmtree(workspace(), ignore_errors=True)
    for key in list(st.session_state.keys()):
        del st.session_state[key]


def flash(message: str, kind: str = "success") -> None:
    """A message shown once on the next page render (survives a rerun)."""
    st.session_state.flash = (kind, message)


def show_flash() -> None:
    item = st.session_state.get("flash")
    if item:
        kind, message = item
        getattr(st, kind if kind in {"success", "info", "warning", "error"} else "info")(message)
        st.session_state.flash = None
