"""
Posting - the posting queue, batch history and the mock ERP.

Confirmed allocations that pass the ledger controls are Ready to Post.  A
batch posts them to the mock ERP one line at a time; each line is idempotent
by its posting key, failed lines can be retried on their own, and a line
whose outcome was lost is resolved from the ERP's records (Sync with ERP).
Nothing here changes a bank statement or an invoice: it posts allocations.
"""

from __future__ import annotations

import pandas as pd
import streamlit as st

from app.ui import components as c
from app.ui import fmt, layout, services, state

layout.header("Posting", "Post confirmed allocations to the mock ERP in batches; retry failures safely.")

c.callout("Mock ERP: a local sub-ledger that simulates cash application. No real ERP, bank or GL is connected. "
          "Cash Receipt Posting (Dr Cash / Cr Payment Clearing) happens once per receipt; Cash Application "
          "(Dr Payment Clearing / Cr AR) never re-creates the receipt.", "warn")

# Posting position across runs, from the business ledger (amounts per currency, never combined).
_queue, _receipts = services.posting_queue(), services.ledger_receipts()
_ready = _queue.groupby("Currency")["Amount"].sum() if not _queue.empty else pd.Series(dtype=float)
c.stat_row([
    ("Allocations in Queue (Ready or Failed)", len(_queue)),
    ("Queue Amount", " · ".join(fmt.money(v, cur) for cur, v in _ready.items()) or "None"),
    ("Receipts Posted", int((_receipts["Posting Status"] == "Posted").sum()) if not _receipts.empty else 0),
    ("Receipts Failed", int((_receipts["Posting Status"] == "Posting Failed").sum()) if not _receipts.empty else 0,
     "danger"),
])

queue_tab, history_tab, erp_tab = st.tabs(["Posting Queue", "Posting History", "Mock ERP"])

with queue_tab:
    queue = services.posting_queue()
    if queue.empty:
        c.empty_state("Nothing is ready to post.",
                      "Allocations become Ready to Post when they are confirmed (automatically for clear matches, or "
                      "by a reviewer) and pass the ledger controls.")
    else:
        view = queue[["Allocation ID", "Receipt", "Invoice", "Kind", "Currency", "Amount", "Status", "Source", "Method"]].copy()
        view.insert(0, "Post", True)
        edited = st.data_editor(view, hide_index=True, use_container_width=True, key="posting_select",
                                disabled=[col for col in view.columns if col != "Post"],
                                column_config={"Amount": c.money_col("Amount"),
                                               "Allocation ID": c.text_col("Allocation ID", pinned=True),
                                               "Method": c.text_col("Method", width="large"),
                                               "Post": st.column_config.CheckboxColumn("Post", width="small")})
        chosen = edited.loc[edited["Post"], "Allocation ID"].tolist()
        totals = edited.loc[edited["Post"]].groupby("Currency")["Amount"].sum()
        st.caption("Selected: " + (" · ".join(f"{cur} {amt:,.2f}" for cur, amt in totals.items()) or "nothing")
                   + ". A receipt's recognised fee is added to the batch automatically; amounts are never combined "
                     "across currencies.")
        if st.button(f"Post {len(chosen)} Allocation(s)", type="primary",
                     disabled=not chosen or st.session_state.busy or not st.session_state.reviewer):
            ok, message = services.post_selected(chosen)
            state.flash(message, "success" if ok else "error")
            st.rerun()
        if not st.session_state.reviewer:
            st.caption("Enter your reviewer name in Settings to post.")

with history_tab:
    led = services.ledger()
    batches = pd.DataFrame(led.batches())
    cols = st.columns([4, 1.4])
    cols[0].markdown("Each batch is idempotent: the same allocations always give the same batch, and an allocation "
                     "already posted is never sent twice.", unsafe_allow_html=True)
    if cols[1].button("Sync with ERP", use_container_width=True,
                      help="Resolve lines left in progress (e.g. the ERP posted but the response was lost)."):
        ok, message = services.sync_erp()
        state.flash(message, "success" if ok else "error")
        st.rerun()
    if batches.empty:
        c.empty_state("No posting batches yet.")
    else:
        st.dataframe(batches[["batch_id", "status", "lines", "posted", "failed", "created_by", "created_at", "updated_at"]]
                     .rename(columns={"batch_id": "Batch", "status": "Status", "lines": "Lines", "posted": "Posted",
                                      "failed": "Failed", "created_by": "Created By", "created_at": "Created At",
                                      "updated_at": "Updated At"}),
                     hide_index=True, use_container_width=True)
        batch = st.selectbox("Batch detail", batches["batch_id"].tolist(), key="posting_batch")
        lines = pd.DataFrame(led.batch_lines(batch))
        if not lines.empty:
            lines["Amount"] = lines["amount_cents"] / 100
            st.dataframe(lines[["allocation_id", "receipt_id", "invoice_id", "kind", "currency", "Amount", "status",
                                "attempts", "erp_reference", "error"]].rename(columns={
                "allocation_id": "Allocation", "receipt_id": "Receipt", "invoice_id": "Invoice", "kind": "Kind",
                "currency": "Currency", "status": "Status", "attempts": "Attempts", "erp_reference": "ERP Reference",
                "error": "Error"}), hide_index=True, use_container_width=True,
                column_config={"Amount": c.money_col("Amount"), "Error": st.column_config.TextColumn(width="large")})
            failed = int((lines["status"] == "FAILED").sum())
            if st.button(f"Retry {failed} Failed Line(s)", disabled=not failed or st.session_state.busy):
                ok, message = services.retry_batch(batch)
                state.flash(message, "success" if ok else "error")
                st.rerun()

with erp_tab:
    erp = services.erp()
    left, right = st.columns(2)
    with left:
        st.markdown("### ERP Open AR")
        open_ar = erp.open_ar()
        if open_ar.empty:
            c.empty_state("The mock ERP has no invoices yet.", "It is seeded from the AR file on the first run.")
        else:
            totals = open_ar.groupby("Currency")["ERP Open Amount"].sum()
            st.caption("Open AR by currency: " + " · ".join(f"{k} {v:,.2f}" for k, v in totals.items()))
            st.dataframe(open_ar, hide_index=True, use_container_width=True, height=300,
                         column_config={"Original Open": c.money_col("Original Open"),
                                        "ERP Open Amount": c.money_col("ERP Open Amount")})
    with right:
        st.markdown("### ERP Receipts (Unapplied Cash)")
        receipts = erp.receipts()
        if receipts.empty:
            c.empty_state("No receipt has been registered in the ERP yet.", "A receipt is registered on its first posting.")
        else:
            st.dataframe(receipts, hide_index=True, use_container_width=True, height=300,
                         column_config={"Net Cash": c.money_col("Net Cash"),
                                        "ERP Unapplied (Clearing)": c.money_col("ERP Unapplied (Clearing)")})
    st.markdown("### ERP Journal")
    journal = erp.journal()
    if journal.empty:
        st.caption("No postings yet.")
    else:
        st.dataframe(journal, hide_index=True, use_container_width=True, height=280,
                     column_config={"Debit": c.money_col("Debit"), "Credit": c.money_col("Credit")})
    st.caption(f"Next reconciliation: Reprocess Exceptions reads this open AR ({fmt.esc('ERP balance synchronisation')}).")
