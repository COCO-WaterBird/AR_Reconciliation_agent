"""
The continuous reconciliation cycle: runs, reprocessing, posting and ERP sync.

A thin layer over the existing services - it adds no matching or control
logic of its own:

* :func:`new_run` - a New Reconciliation Run on new input files.  The mock
  ERP's open AR is seeded from the AR file once (it is never overwritten);
  what earlier runs confirmed or posted is reserved by the ledger, so only
  the remainder is matched.
* :func:`reprocess` - Reprocess Exceptions: the latest run's bank file, the
  ERP's *current* open AR (ERP balance synchronisation) and optionally new
  structured inputs or evidence.  Fully allocated receipts are skipped; the
  rest are matched for what is still available.
* :func:`post` - mark ready, batch and post selected allocations to the ERP.
* :func:`retry` / :func:`sync` - re-send failed lines only; resolve lines
  whose outcome was lost.

Confirmed allocations are never re-matched: they go straight to the posting
queue.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd

from ar_reconciliation.config import AR_SHEET
from ar_reconciliation.erp import MockERP
from ar_reconciliation.ledger import LedgerStore

__all__ = ["new_run", "reprocess", "post", "retry", "sync", "erp_open_ar_file"]


def erp_open_ar_file(workspace: Path) -> Path:
    return Path(workspace) / "erp_sync" / "ERP_Open_AR.xlsx"


def new_run(bank_path: Path, ar_path: Path, output_path: Path, ledger: LedgerStore, erp: MockERP,
            inputs: Any | None = None, verbose: bool = False):
    from ar_reconciliation.services import run_reconciliation

    erp.seed_open_ar(pd.read_excel(ar_path, sheet_name=AR_SHEET))
    return run_reconciliation(bank_path=bank_path, ar_path=ar_path, output_path=output_path, verbose=verbose,
                              enrichment_inputs=inputs, ledger=ledger, run_type="NEW")


def reprocess(output_path: Path, ledger: LedgerStore, erp: MockERP, workspace: Path,
              inputs: Any | None = None, verbose: bool = False):
    """Re-match the unresolved remainder against the ERP's current open AR."""
    from ar_reconciliation.services import run_reconciliation

    latest = ledger.latest_run()
    if latest is None:
        raise ValueError("There is no completed run to reprocess. Run a new reconciliation first.")
    ar_file = erp.export_open_ar(erp_open_ar_file(workspace))
    return run_reconciliation(bank_path=Path(latest["bank_file"]), ar_path=ar_file, output_path=output_path,
                              verbose=verbose, enrichment_inputs=inputs, ledger=ledger, run_type="REPROCESS")


def post(ledger: LedgerStore, erp: MockERP, allocation_ids: list[str], user: str) -> tuple[str, dict[str, int]]:
    """Batch the selected Ready-to-Post allocations and post them (synchronous)."""
    ledger.refresh_ready()
    batch_id = ledger.create_batch(allocation_ids, user)
    return batch_id, ledger.post_batch(batch_id, erp)


def retry(ledger: LedgerStore, erp: MockERP, batch_id: str) -> dict[str, int]:
    return ledger.retry_failed(batch_id, erp)


def sync(ledger: LedgerStore, erp: MockERP) -> int:
    return ledger.sync_with_erp(erp)
