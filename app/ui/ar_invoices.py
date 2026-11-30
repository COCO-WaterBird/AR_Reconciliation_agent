"""AR Invoices tab of the Reconciliation page: the same allocations as the bank view, grouped by invoice."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from ar_reconciliation.core.text_safety import csv_safe
from ar_reconciliation.reporting.invoices import AR_STATUSES, POSTING_STATUSES

from app.ui import components as c
from app.ui import fmt, services

MONEY = ["Original Invoice Amount", "Open Amount at Import", "Previously Allocated (Ledger)",
         "Opening Balance (This Run)", "Cash Applied (This Run)", "Authorized Adjustments (This Run)",
         "Projected Remaining Balance", "Credit Balance", "Proposed Cash (Ledger)",
         "Confirmed Cash - Not Posted (Ledger)", "Posted Cash (ERP)", "Confirmed Non-cash - Not Posted (Ledger)",
         "Posted Non-cash (ERP)"]


def render(run_id: str) -> None:
    view = services.ar_invoices()
    if view.empty:
        st.info("This run has no AR invoices.")
        return
    st.caption("**AR Status (Projected)** is this run's result before posting: opening balance for this run minus "
               "cash applied and authorized adjustments. It is not ERP clearance. Ledger columns show each "
               "allocation's lifecycle stage across runs; only **Posted (ERP)** amounts are in the ERP.")

    counts = view["AR Status (Projected)"].value_counts()
    options = ["All Invoices"] + [s for s in AR_STATUSES if counts.get(s, 0)]
    labels = [f"{o} ({len(view) if o == 'All Invoices' else int(counts[o])})" for o in options]
    chosen = st.segmented_control("AR Status", labels, default=labels[0], key="ar_view", label_visibility="collapsed")
    status = (chosen or labels[0]).rsplit(" (", 1)[0]

    filters = st.columns([3, 1.2, 1.5, 1.2])
    search = filters[0].text_input("Search", placeholder="Search by invoice, customer or receipt ID",
                                   label_visibility="collapsed", key="ar_search")
    currency = filters[1].selectbox("Currency", ["All Currencies"] + sorted(view["Currency"].unique()),
                                    label_visibility="collapsed", key="ar_currency")
    posting = filters[2].selectbox("Posting Status", ["All Posting Statuses"] + list(POSTING_STATUSES),
                                   label_visibility="collapsed", key="ar_posting")
    disputed = filters[3].checkbox("Disputed / On Hold only", key="ar_disputed")

    frame = view if status == "All Invoices" else view[view["AR Status (Projected)"] == status]
    if search:
        needle = search.strip().lower()
        haystack = frame[["Invoice Number", "Customer Name", "ERP Customer ID", "Related Receipt IDs"]].astype(str)
        frame = frame[haystack.apply(lambda r: needle in " ".join(r).lower(), axis=1)]
    if currency != "All Currencies":
        frame = frame[frame["Currency"] == currency]
    if posting != "All Posting Statuses":
        frame = frame[frame["Posting Status"] == posting]
    if disputed:
        frame = frame[frame["Disputed / On Hold"] == "Yes"]

    display = frame.copy()
    for column in MONEY:
        display[column] = pd.to_numeric(display[column], errors="coerce") / 100
    for column in ("Invoice Date", "Due Date"):
        display[column] = pd.to_datetime(display[column], errors="coerce")
    st.caption(f"{len(display):,} of {len(view):,} invoices. Select a row to trace its receipts, approvals and "
               "postings. Amounts are per invoice currency and never added across currencies.")
    event = st.dataframe(display, hide_index=True, use_container_width=True, height=420, on_select="rerun",
                         selection_mode="single-row", key="ar_table", column_config={
                             "Invoice Number": st.column_config.TextColumn("Invoice ID", width=120, pinned=True),
                             "Customer Name": st.column_config.TextColumn("Customer Name", width=180),
                             "Invoice Date": c.date_col("Invoice Date", width=105),
                             "Due Date": c.date_col("Due Date", width=105),
                             **{m: c.money_col(m, width=150) for m in MONEY},
                             "Previously Allocated (Ledger)": c.money_col(
                                 "Previously Allocated (Ledger)", width=170,
                                 help="Allocated by earlier runs (business ledger); excluded from this run's opening."),
                             "Projected Remaining Balance": c.money_col(
                                 "Projected Remaining", width=150,
                                 help="Opening balance for this run - cash applied - authorized adjustments. "
                                      "Projected: not yet posted to the ERP."),
                             "AR Status (Projected)": st.column_config.TextColumn("AR Status (Projected)", width=150),
                             "Posting Status": st.column_config.TextColumn("Posting Status", width=150),
                             "Related Receipt IDs": st.column_config.TextColumn("Related Receipts", width=200),
                         })
    st.download_button("Download Filtered Invoices (CSV)", csv_safe(display).to_csv(index=False).encode(),
                       file_name=f"ar_invoices_{run_id}.csv", mime="text/csv", key="ar_download")

    rows = event.selection.rows if event and event.selection else []
    if rows:
        _detail(display.iloc[rows[0]])


def _detail(row: pd.Series) -> None:
    cur = row["Currency"]
    receipts = [r for r in str(row["Related Receipt IDs"]).split(", ") if r]
    trace = services.invoice_trace(row["Invoice Number"], receipts)
    with st.container(border=True):
        st.markdown(f"### {fmt.esc(row['Invoice Number'])} — {fmt.esc(row['Customer Name'])}", unsafe_allow_html=True)
        a, b = st.columns(2)
        with a:
            st.markdown("**This Run (Projected)**")
            c.kv([
                ("Open Amount at Import", fmt.money(row["Open Amount at Import"], cur)),
                ("Previously Allocated (Ledger)", fmt.money(row["Previously Allocated (Ledger)"], cur)),
                ("Opening Balance (This Run)", fmt.money(row["Opening Balance (This Run)"], cur)),
                ("Cash Applied", fmt.money(row["Cash Applied (This Run)"], cur)),
                ("Authorized Adjustments", fmt.money(row["Authorized Adjustments (This Run)"], cur)),
                ("Projected Remaining", fmt.money(row["Projected Remaining Balance"], cur)),
                ("AR Status (Projected)", row["AR Status (Projected)"]),
                ("Aging Bucket", fmt.text(row["Aging Bucket"], "Not Open")),
            ])
        with b:
            st.markdown("**Business Ledger (All Runs)**")
            c.kv([
                ("Proposed Cash (not reserved)", fmt.money(row["Proposed Cash (Ledger)"], cur)),
                ("Confirmed Cash - Not Posted", fmt.money(row["Confirmed Cash - Not Posted (Ledger)"], cur)),
                ("Posted Cash (ERP)", fmt.money(row["Posted Cash (ERP)"], cur)),
                ("Confirmed Non-cash - Not Posted", fmt.money(row["Confirmed Non-cash - Not Posted (Ledger)"], cur)),
                ("Posted Non-cash (ERP)", fmt.money(row["Posted Non-cash (ERP)"], cur)),
                ("Posting Status", row["Posting Status"]),
                ("Disputed / On Hold", row["Disputed / On Hold"] or "No"),
            ])
        st.markdown("**Allocations (receipt → this invoice)**")
        allocations = trace["allocations"]
        if allocations.empty:
            st.caption("No ledger allocation for this invoice.")
        else:
            st.dataframe(allocations[["Receipt", "Kind", "Amount", "Currency", "Status", "Source", "Method", "Reviewer",
                                      "Reason", "Run", "Posting Key"]], hide_index=True, use_container_width=True,
                         column_config={"Amount": c.money_col("Amount")})
        st.markdown("**ERP Postings**")
        if trace["postings"].empty:
            st.caption("Nothing posted for this invoice.")
        else:
            st.dataframe(trace["postings"], hide_index=True, use_container_width=True,
                         column_config={"Amount": c.money_col("Amount")})
        st.markdown("**Approval Records (related receipts)**")
        if trace["approvals"].empty:
            st.caption("No approval decisions recorded for the related receipts.")
        else:
            st.dataframe(trace["approvals"], hide_index=True, use_container_width=True)
