"""
Data Import - what the run covers, the two required files, the optional system
data, then one run.

The scope row is read from the files (receipt period, bank accounts, business
units, currencies); it does not filter anything.  Uploaded files are kept in
the session so they survive page navigation.  The page only validates and
displays; the engine does the reconciliation.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pandas as pd
import streamlit as st

from ar_reconciliation.config import AR_FILE, BANK_FILE

from app.ui import fmt, layout, services, state

layout.header("Data Import", "Select the data to reconcile, validate it and run the reconciliation engine.")

SOURCES = ["Upload My Files", "Use Synthetic Sample Data", "Use Synthetic Enriched Demo"]
source = st.radio("Data source", SOURCES, horizontal=True, key="data_source",
                  help="Mutually exclusive. The run uses only the source selected here; the synthetic data "
                       "contains no real customer data.")
uploading = source == "Upload My Files"
files_state: dict = st.session_state.setdefault("import_files", {})        # role -> (name, bytes, loaded at)
structured_state: dict = st.session_state.setdefault("import_structured", {})  # kind -> (name, bytes, loaded at)


def _stamp(when: datetime) -> str:
    return when.strftime("%b %d, %Y %H:%M")


def _sample(path: Path) -> tuple[str, bytes, str]:
    return path.name, path.read_bytes(), _stamp(datetime.fromtimestamp(path.stat().st_mtime))


# --- Collect the selected source -------------------------------------------------------------
REQUIRED = {"Bank Statement": BANK_FILE, "Open AR Details": AR_FILE}
if uploading:
    files = dict(files_state)
    structured = dict(structured_state)
else:
    files = {role: _sample(path) for role, path in REQUIRED.items()}
    structured = {}
    if source == "Use Synthetic Enriched Demo":
        stamp = _stamp(datetime.fromtimestamp(BANK_FILE.stat().st_mtime))
        structured = {k: (n, d, stamp) for k, (n, d) in services.enriched_demo_files().items()}

checks = {role: services.check_source(role, name, data) for role, (name, data, _) in files.items()}
details = {kind: services.structured_detail(kind, name, data) for kind, (name, data, _) in structured.items()}
scope = services.import_scope(files.get("Bank Statement", (None, None))[1], files.get("Open AR Details", (None, None))[1])

# --- Scope (read from the files) -------------------------------------------------------------
period = (f"{scope['period'][0]:%b %d} – {scope['period'][1]:%b %d, %Y}" if scope["period"] else "From the bank file")
accounts = scope["accounts"]
units = scope["units"]
fields = [
    ("Batch period (bank value dates)", period, ""),
    ("Bank account", (accounts[0] if len(accounts) == 1 else f"{len(accounts)} accounts") if accounts else "From the bank file",
     " · ".join(a.split()[-1] for a in accounts) if len(accounts) > 1 else ""),
    ("Business units", (units[0] if len(units) == 1 else f"{len(units)} business units") if units else "From the AR file",
     ", ".join(units[:3]) + (" …" if len(units) > 3 else "") if len(units) > 1 else ""),
    ("AR as-of (ERP snapshot)", str(scope["ar_as_of"]) if scope["ar_as_of"] else
     ("Not verified" if "Open AR Details" in files else "From the AR file"),
     ("From the AR file" if scope["ar_as_of"] else "No snapshot date in the AR file")
     if "Open AR Details" in files else ""),
    ("Currency", " · ".join(scope["currencies"]) or "From the bank file",
     " · ".join(f"{k} {v}" for k, v in scope["currencies"].items()) + " receipts" if scope["currencies"] else ""),
]
st.markdown(
    '<div class="imp-scope">' + "".join(
        f'<div><div class="lbl">{fmt.esc(label)}</div><div class="fld">{fmt.esc(value)}</div>'
        f'<div class="hint">{fmt.esc(hint)}</div></div>' for label, value, hint in fields
    ) + "</div>",
    unsafe_allow_html=True,
)
for warning in scope["warnings"]:
    st.warning(f"Scope check: {warning}")

# --- Readiness -------------------------------------------------------------------------------
required_ready = sum(1 for role in REQUIRED if role in checks and checks[role].ok)
optional_ready = sum(1 for d in details.values() if d.status != "Invalid")
total = len(REQUIRED) + len(details)
ready_count = required_ready + optional_ready
notes = []
missing_uploads = [role for role in REQUIRED if role not in checks]
if missing_uploads:
    notes.append(f"{len(missing_uploads)} upload{'s' if len(missing_uploads) > 1 else ''} missing")
invalid = [role for role, ch in checks.items() if not ch.ok] + [k for k, d in details.items() if d.status == "Invalid"]
if invalid:
    notes.append(f"{len(invalid)} file{'s' if len(invalid) > 1 else ''} invalid")
remittance = details.get("Remittance Advice")
if remittance and remittance.issues:
    n = len(remittance.issues)
    notes.append(f"{n} remittance record{'s need' if n > 1 else ' needs'} review")
if not details:
    notes.append("no system data (optional)")
pct = int(100 * ready_count / total) if total else 0
st.markdown(
    f'<div class="imp-ready"><div class="top"><b>{ready_count} of {total} sources ready</b>'
    f'<span class="muted">{fmt.esc(" · ".join(notes) or "All sources validated")}</span></div>'
    f'<div class="bar"><div style="width:{pct}%"></div></div></div>',
    unsafe_allow_html=True,
)


# --- Files to upload -------------------------------------------------------------------------
def _pill(status: str, kind: str) -> str:
    icon = {"ok": "✓", "warn": "!", "bad": "✕", "off": ""}[kind]
    return f'<span class="pill {kind}">{icon + " " if icon else ""}{fmt.esc(status)}</span>'


def _preview(frame: pd.DataFrame, key: str, label: str = "Preview") -> None:
    with st.popover(label, use_container_width=False):
        st.dataframe(frame.head(50), hide_index=True, use_container_width=True, height=300, key=key)


st.markdown("### Files to upload")
DESCRIPTIONS = {
    "Bank Statement": "Excel (.xlsx), sheet 'Bank Receipts' · one row per receipt",
    "Open AR Details": "ERP open invoices · Excel (.xlsx), sheet 'Open AR'",
}
TITLES = {"Bank Statement": "Bank statement", "Open AR Details": "ERP open invoices"}
cards = st.columns(2)
for col, role in zip(cards, REQUIRED):
    with col.container(border=True):
        check = checks.get(role)
        status = ("Ready", "ok") if check and check.ok else (("Invalid", "bad") if check else ("Missing", "warn"))
        st.markdown(f'<div class="imp-card-head"><div><b>{TITLES[role]}</b><div class="muted">{DESCRIPTIONS[role]}</div>'
                    f'</div>{_pill(*status)}</div>', unsafe_allow_html=True)
        if check is None:
            upload = st.file_uploader(f"Upload the {TITLES[role].lower()}", type=["xlsx"], key=f"imp_{role}_upload",
                                      label_visibility="collapsed")
            if upload is not None:
                files_state[role] = (upload.name, upload.getvalue(), _stamp(datetime.now()))
                st.rerun()
            continue
        name, data, loaded = files[role]
        if role == "Bank Statement" and scope["period"]:
            facts = f"{scope['period'][0]:%b %d} – {scope['period'][1]:%b %d} · {check.records:,} transactions"
        else:
            facts = f"{check.records:,} {'invoices' if role == 'Open AR Details' else 'rows'}"
        origin = f"uploaded {loaded}" if uploading else "synthetic sample"
        chip, actions = st.columns([3, 2], vertical_alignment="center")
        chip.markdown(f'<div class="imp-file"><span class="ico">▤</span><div><b>{fmt.esc(name)}</b><div class="muted">'
                      f'{fmt.esc(facts)} · {fmt.esc(origin)}</div></div></div>', unsafe_allow_html=True)
        with actions:
            a, b = st.columns(2)
            with a:
                _preview(check.preview, f"imp_prev_{role}")
            if uploading and b.button("Replace", key=f"imp_replace_{role}", use_container_width=True):
                files_state.pop(role, None)
                st.rerun()
        if check.missing:
            st.error(f"Missing required fields: {', '.join(check.missing)}. Add them and upload again.")
        for issue in check.issues:
            st.markdown(f'<div class="imp-note">⚠ {fmt.esc(issue)}</div>', unsafe_allow_html=True)

# --- System data -----------------------------------------------------------------------------
st.markdown('<div class="imp-sys-title"><h3>System data</h3><span class="muted">Optional · used before matching; '
            'only exact, conflict-free remittance and contract facts can match automatically</span></div>',
            unsafe_allow_html=True)
contracts = details.get("Contract Schedule")
rows = [
    ("Customer Master", "Customer master", "Aliases, parent, currency, email domains", details.get("Customer Master"),
     lambda d: d.used),
    ("Contract Schedule", "Contract data", "Contract terms, allowed deductions", contracts,
     lambda d: int(d.frame["contract_id"].nunique()) if not d.frame.empty else 0),
    (None, "Payment schedule", "Derived from contracts (instalments)", contracts, lambda d: d.used),
    ("Remittance Advice", "Remittance advice", "Customer allocations and deductions", remittance, lambda d: d.used),
    ("Payment Settlement", "Payment settlements", "Gross / fee / net per channel payment",
     details.get("Payment Settlement"), lambda d: d.used),
]
with st.container(border=True):
    st.markdown('<div class="imp-sys-head"><span>Source</span><span class="r">Records</span><span>Data as of</span>'
                '<span>Status</span><span></span></div>', unsafe_allow_html=True)
    for kind, title, subtitle, detail, count in rows:
        cols = st.columns([3, 1, 1.6, 2, 2.2], vertical_alignment="center")
        origin = (f"{structured[kind or 'Contract Schedule'][0]}" if detail is not None else
                  ("Not provided" if uploading or source == "Use Synthetic Sample Data" else ""))
        cols[0].markdown(f'<div class="imp-src"><b>{title}</b><div class="muted">{fmt.esc(subtitle)} · '
                         f'{fmt.esc(origin)}</div></div>', unsafe_allow_html=True)
        if detail is None:
            cols[1].markdown('<div class="imp-num muted">—</div>', unsafe_allow_html=True)
            cols[2].markdown('<span class="muted">—</span>', unsafe_allow_html=True)
            cols[3].markdown(_pill("Not provided", "off"), unsafe_allow_html=True)
        else:
            cols[1].markdown(f'<div class="imp-num">{count(detail):,}</div>', unsafe_allow_html=True)
            cols[2].markdown(f'<span>{fmt.esc(structured[kind or "Contract Schedule"][2])}</span>', unsafe_allow_html=True)
            if detail.status == "Invalid":
                cols[3].markdown(_pill("Invalid", "bad") + f'<div class="muted">{fmt.esc(detail.issues[0]["Issue"] if detail.issues else "")}</div>',
                                 unsafe_allow_html=True)
            elif detail.issues and kind is not None:
                cols[3].markdown(_pill(f"{len(detail.issues)} need review", "warn") +
                                 f'<div class="muted">{detail.used:,} validated; rows with issues are not used</div>',
                                 unsafe_allow_html=True)
            else:
                cols[3].markdown(_pill("Ready", "ok"), unsafe_allow_html=True)
        with cols[4]:
            a, b = st.columns(2)
            with a:
                frame = detail.frame if detail is not None else pd.DataFrame()
                if kind is None and not frame.empty:  # the instalment view of the contract schedule
                    frame = frame[[x for x in ("contract_id", "invoice_number", "installment_number",
                                               "installment_count", "due_date", "installment_amount", "currency")
                                   if x in frame.columns]]
                if detail is not None and detail.issues and kind is not None:
                    with st.popover(f"Review {len(detail.issues)}"):
                        st.markdown("**Rows not used**")
                        st.dataframe(pd.DataFrame(detail.issues)[["Row", "Issue"]], hide_index=True,
                                     use_container_width=True, key=f"imp_iss_{title}")
                        if not frame.empty:
                            st.markdown("**Rows used**")
                            st.dataframe(frame.head(50), hide_index=True, use_container_width=True,
                                         key=f"imp_used_{title}")
                elif not frame.empty:
                    _preview(frame, f"imp_prev_sys_{title}")
            with b:
                if uploading and kind is not None:
                    with st.popover("Replace" if detail is not None else "Upload", use_container_width=True):
                        upload = st.file_uploader(f"{title} (CSV or Excel)", type=["csv", "xlsx"],
                                                  key=f"imp_{kind}_upload")
                        if upload is not None:
                            structured_state[kind] = (upload.name, upload.getvalue(), _stamp(datetime.now()))
                            st.rerun()
                        if detail is not None and st.button("Remove", key=f"imp_rm_{kind}"):
                            structured_state.pop(kind, None)
                            st.rerun()

    # Payment emails: evidence for review and the AI only (G2) - never counted as a matching source.
    emails, last_sync = services.mailbox_summary()
    gmail_ok, gmail_text = services.gmail_status()
    demo_mailbox = source == "Use Synthetic Enriched Demo"
    cols = st.columns([3, 1, 1.6, 2, 2.2], vertical_alignment="center")
    when = pd.to_datetime(last_sync).tz_convert(None).strftime("%b %d, %Y %H:%M UTC") if last_sync else ""
    mailbox = "Demo mailbox" if demo_mailbox else ("Gmail (read-only)" if gmail_ok else "Gmail not configured")
    cols[0].markdown(f'<div class="imp-src"><b>Payment emails</b><div class="muted">{mailbox} · '
                     f'{fmt.esc("last sync " + when if when else "not synced yet")}</div></div>', unsafe_allow_html=True)
    cols[1].markdown(f'<div class="imp-num">{emails:,}</div>' if emails else '<div class="imp-num muted">—</div>',
                     unsafe_allow_html=True)
    cols[2].markdown(f"<span>{fmt.esc(when) if last_sync else '—'}</span>", unsafe_allow_html=True)
    cols[3].markdown(_pill("Evidence only", "off") + '<div class="muted">For review and AI; never auto-matches</div>',
                     unsafe_allow_html=True)
    with cols[4]:
        a, b = st.columns(2)
        if a.button("View", key="imp_mail_view", help="Open the Evidence Center"):
            st.switch_page("views/evidence.py")
        if b.button("↻ Sync", key="imp_mail_sync", disabled=not (demo_mailbox or gmail_ok) or st.session_state.busy,
                    help="Fetch new messages only (read-only)." if (demo_mailbox or gmail_ok) else gmail_text,
                    use_container_width=True):
            ok, message, _ = services.sync_mail("local" if demo_mailbox else "gmail")
            state.flash(message, "success" if ok else "error")
            st.rerun()

# --- Run bar ---------------------------------------------------------------------------------
structured_ok = all(d.status != "Invalid" for d in details.values())
ready = structured_ok and len(checks) == 2 and all(ch.ok for ch in checks.values())
if missing_uploads:
    message, tone = f"Upload the {' and the '.join({"Bank Statement": "bank statement", "Open AR Details": "ERP open invoices"}[r] for r in missing_uploads)} to continue.", "warn"
elif not ready:
    message, tone = "Fix the invalid files above to continue.", "bad"
else:
    parts = [f"{TITLES[r]}: {files[r][0]}" for r in REQUIRED]
    extra = (f" Plus {len(details)} system data file{'s' if len(details) > 1 else ''}; the run is repeated without "
             "them for the Enrichment Impact comparison." if details else "")
    reviewed = " Remittance rows with issues are excluded." if remittance and remittance.issues else ""
    message, tone = "Ready. " + " · ".join(parts) + "." + extra + reviewed, "ok"
if state.has_run() and ready:
    message += " Running again replaces the current run's results."
with st.container(border=True):
    left, right = st.columns([4, 1.2], vertical_alignment="center")
    icon = {"ok": "✓", "warn": "ⓘ", "bad": "✕"}[tone]
    left.markdown(f'<div class="imp-runmsg {tone}"><span>{icon}</span>{fmt.esc(message)}</div>', unsafe_allow_html=True)
    clicked = right.button("Run Reconciliation", type="primary", disabled=not ready or st.session_state.busy,
                           use_container_width=True)
if clicked:
    with st.status("Running the reconciliation engine...", expanded=False) as status:
        ok, result = services.run(files["Bank Statement"][:2] if uploading else None,
                                  files["Open AR Details"][:2] if uploading else None, source,
                                  {k: v[:2] for k, v in structured.items()} or None)
        status.update(label=result, state="complete" if ok else "error")
    if ok:
        if structured:
            state.flash(result + " The baseline and enriched runs are compared below.")
            st.switch_page("views/enrichment.py")
        state.flash(result + " The executive summary is below.")
        st.switch_page("views/overview.py")
    else:
        st.error(result)
