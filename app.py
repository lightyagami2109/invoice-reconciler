"""Recon: match bank payments to invoices, see who still owes what, draft the follow-ups.

Run:  streamlit run app.py
"""

from __future__ import annotations

import io
import os
from pathlib import Path

import pandas as pd
import streamlit as st

import ui
from recon import (BANK_FIELDS, INVOICE_FIELDS, Settings, detect_columns, normalize_invoices,
                   normalize_payments, read_table, reconcile)
from recon.money import fmt_inr
from recon.report import build_excel, matches_table, open_invoices_table, unmatched_table
from recon.reminders import ai_reminder, overdue_by_customer, template_reminder

SAMPLE_DIR = Path(__file__).parent / "sample_data"
SAMPLE_COMPANY = "Bright Path Logistics Pvt Ltd"

FIELD_LABELS = {
    "date": "Date", "description": "Narration", "reference": "Reference no.", "credit": "Money in",
    "debit": "Money out", "amount": "Signed amount (one column for both)",
    "invoice_no": "Invoice number", "customer": "Customer", "taxable_value": "Value before GST",
    "invoice_date": "Invoice date", "due_date": "Due date",
}
MONEY = st.column_config.NumberColumn(format="localized")
DATE = st.column_config.DateColumn(format="DD MMM YYYY")
MAX_LEDGER_ROWS = 40  # beyond this, a sortable table is easier to work through

st.set_page_config(page_title="Recon: payment reconciliation", page_icon=":material/fact_check:",
                   layout="wide")
st.html(ui.CSS)


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------

@st.cache_data(show_spinner=False)
def load_raw(data: bytes, filename: str, kind: str) -> pd.DataFrame:
    fields = BANK_FIELDS if kind == "bank" else INVOICE_FIELDS
    return read_table(io.BytesIO(data), fields, filename)


def secret_key() -> str:
    try:
        return st.secrets.get("GEMINI_API_KEY", "") or os.getenv("GEMINI_API_KEY", "")
    except Exception:  # no secrets.toml
        return os.getenv("GEMINI_API_KEY", "")


def column_picker(table: pd.DataFrame, fields: dict, key: str) -> dict[str, str | None]:
    """Dropdowns pre-filled with the auto-detected columns, so a person can correct them."""
    detected = detect_columns(list(table.columns), fields)
    options = ["Not in this file"] + list(table.columns)
    grid = st.columns(3)
    mapping = {}
    for n, field in enumerate(fields):
        current = detected[field]
        choice = grid[n % 3].selectbox(FIELD_LABELS[field], options,
                                       index=options.index(current) if current else 0, key=f"{key}_{field}")
        mapping[field] = None if choice == options[0] else choice
    st.dataframe(table.head(5), hide_index=True)
    return mapping


# ---------------------------------------------------------------------------
# Sidebar
# ---------------------------------------------------------------------------

with st.sidebar:
    st.subheader("Your files")
    source = st.radio("Files", ["Try the sample data", "Use my own files"], label_visibility="collapsed")
    if source == "Try the sample data":
        st.caption("A fictional logistics company's bank statement and invoices for September and October, "
                   "with the usual mess: junk lines above the header, names cut short, part payments and TDS.")
        bank = ((SAMPLE_DIR / "bank_statement.csv").read_bytes(), "bank_statement.csv")
        invoices = ((SAMPLE_DIR / "invoices.csv").read_bytes(), "invoices.csv")
        company = SAMPLE_COMPANY
    else:
        bank_file = st.file_uploader("Bank statement", type=["csv", "xlsx", "xls"])
        invoice_file = st.file_uploader("Invoice list", type=["csv", "xlsx", "xls"])
        company = st.text_input("Your company name", "Your Company")
        st.caption("Files stay on the machine running Recon. Nothing is uploaded anywhere else.")
        bank = (bank_file.getvalue(), bank_file.name) if bank_file else None
        invoices = (invoice_file.getvalue(), invoice_file.name) if invoice_file else None

    with st.expander("Matching rules"):
        tolerance = st.number_input("Treat amounts as equal within (₹)", min_value=0.0, max_value=1000.0,
                                    value=1.0, step=1.0)
        threshold = st.slider("How closely names must match", 70, 100, 85,
                              help="Lower catches more names the bank cut short, but risks wrong matches.")
        days_after = st.slider("Accept payments up to this many days after the due date", 0, 180, 60)
        tds_labels = st.multiselect("TDS rates customers may deduct", ["1%", "2%", "10%"],
                                    default=["1%", "2%", "10%"])

    with st.expander("Reminder emails with AI"):
        api_key = secret_key()
        if api_key:
            st.caption("Gemini key loaded from settings.")
        else:
            api_key = st.text_input("Gemini API key", type="password",
                                    help="Used only to reword reminder emails. Never saved.")
        st.caption("Only the overdue invoices for the customer you pick are sent. The bank statement never is.")


# ---------------------------------------------------------------------------
# Main page
# ---------------------------------------------------------------------------

if not bank or not invoices:
    st.html('<div class="rc-word">Recon</div>'
            '<p class="rc-sub">Match bank payments to invoices, see who still owes what, '
            'and draft the follow-ups.</p>')
    st.info("Add your bank statement and invoice list (CSV or Excel) in the sidebar, "
            "or switch to the sample data to see how it works.")
    st.stop()

bank_raw = load_raw(*bank, kind="bank")
invoice_raw = load_raw(*invoices, kind="invoices")

# Column mapping widgets must run before we can read the files, but they belong lower on the page,
# so render them into a placeholder that sits under the header.
header_slot = st.container()
mapping_slot = st.container()

with mapping_slot.expander("How Recon read your files"):
    st.caption("Recon works out which column is which. If a guess is wrong, pick the right column "
               "and everything updates.")
    bank_tab, invoice_tab = st.tabs([f"Bank statement ({bank[1]})", f"Invoice list ({invoices[1]})"])
    with bank_tab:
        bank_map = column_picker(bank_raw, BANK_FIELDS, key=f"bank_{source}_{bank[1]}")
    with invoice_tab:
        invoice_map = column_picker(invoice_raw, INVOICE_FIELDS, key=f"inv_{source}_{invoices[1]}")

try:
    payments = normalize_payments(bank_raw, bank_map)
    invoice_list = normalize_invoices(invoice_raw, invoice_map)
except ValueError as err:
    st.error(f"{err}. Open **How Recon read your files** and pick the right column.")
    st.stop()

if payments.empty or invoice_list.empty:
    st.warning("No incoming payments or no invoices were found. Open **How Recon read your files** "
               "and check the columns.")
    st.stop()

settings = Settings(
    amount_tolerance=tolerance,
    name_threshold=threshold,
    days_after_due=days_after,
    tds_rates=tuple(float(t.rstrip("%")) / 100 for t in tds_labels),
)
result = reconcile(payments, invoice_list, settings)
s = result.summary

with header_slot:
    left, right = st.columns([3, 1], vertical_alignment="center")
    left.html(ui.header(company, result, payments, len(invoice_list)))
    right.download_button("Download Excel report", data=build_excel(result, company),
                          file_name=f"reconciliation_{result.as_of:%Y-%m-%d}.xlsx",
                          mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                          type="primary", icon=":material/download:", width="stretch")

st.html(ui.summary(result))

reminders = overdue_by_customer(result.open_invoices)
tabs = st.tabs([
    f"To check ({s['needs_review']})",
    f"Didn’t match ({s['unmatched']})",
    f"Reconciled ({s['auto_matched']})",
    f"Who owes you ({s['open_invoices']})",
    f"Reminders ({len(reminders)})",
])

match_columns = {
    "Date": DATE, "Received (₹)": MONEY, "Applied (₹)": MONEY, "TDS (₹)": MONEY, "Excess (₹)": MONEY,
    "Narration": st.column_config.TextColumn(width="medium"),
    "Why": st.column_config.TextColumn(width="large"),
}
match_order = ["Date", "Received (₹)", "Invoices", "Customer", "Matched by", "Why", "TDS (₹)",
               "Excess (₹)", "Narration", "Payment"]

with tabs[0]:
    review = result.needs_review
    if review.empty:
        st.success("Nothing to check. Every match is a confident one.")
    else:
        st.caption("Probably right, but confirm these before posting them in your books.")
        if len(review) <= MAX_LEDGER_ROWS:
            st.html(ui.check_rows(review))
        else:
            st.dataframe(matches_table(review), hide_index=True, column_config=match_columns,
                         column_order=match_order)

with tabs[1]:
    unmatched = result.unmatched_payments
    if unmatched.empty:
        st.success("Every payment matched an invoice.")
    else:
        st.caption("Money that came in but doesn’t fit any open invoice, with what Recon could tell about it.")
        if len(unmatched) <= MAX_LEDGER_ROWS:
            st.html(ui.miss_rows(unmatched))
        else:
            st.dataframe(unmatched_table(unmatched), hide_index=True,
                         column_config={"Date": DATE, "Received (₹)": MONEY,
                                        "What we found": st.column_config.TextColumn(width="large")})

with tabs[2]:
    st.caption("The narration has the invoice number, or the customer name and amount line up exactly.")
    st.dataframe(matches_table(result.auto_matched), hide_index=True, column_config=match_columns,
                 column_order=match_order)

with tabs[3]:
    if result.open_invoices.empty:
        st.success("Every invoice is paid.")
    else:
        st.html(ui.owed_by_customer(result))
        with st.expander(f"All {s['open_invoices']} open invoices"):
            st.dataframe(open_invoices_table(result), hide_index=True,
                         column_config={"Invoice date": DATE, "Due date": DATE,
                                        **{c: MONEY for c in ["Total (₹)", "Received (₹)", "TDS (₹)",
                                                              "Balance (₹)"]}})

with tabs[4]:
    if not reminders:
        st.success("No overdue invoices, so there’s nobody to remind.")
    else:
        customer = st.selectbox("Who to remind", list(reminders),
                                format_func=lambda c: f"{c}: {fmt_inr(reminders[c]['balance'].sum())} overdue")
        rows = reminders[customer]
        draft_key = f"ai_draft::{customer}"
        if st.button("Reword with AI", icon=":material/edit_note:", disabled=not api_key,
                     help=None if api_key else "Add a Gemini API key under Reminder emails with AI."):
            with st.spinner("Writing the email..."):
                try:
                    st.session_state[draft_key] = ai_reminder(customer, rows, company, api_key)
                except Exception as err:  # network, quota, bad key: keep the template
                    st.warning(f"The AI draft didn’t work ({type(err).__name__}), so here’s the standard email.")
        draft = st.session_state.get(draft_key) or template_reminder(customer, rows, company)
        st.code(draft, language=None, wrap_lines=True)
        st.caption("Copy it with the button in the box’s top-right corner.")

st.divider()
with st.expander("How the matching works"):
    st.markdown(
        """
Recon checks every incoming payment in four passes, strongest evidence first. Once a pass places a
payment, weaker passes never touch it.

1. **Invoice number in the narration.** Finds `INV-1042` however it was typed (`inv1042`, `INV 1042`).
   Also spots part payments, overpayments, TDS deductions and payments for invoices already paid.
2. **Customer name and amount.** Fuzzy name matching copes with banks cutting names short. Also catches
   payments made after deducting TDS, worked out on the value before GST.
3. **Customer name and several invoices.** One payment that settles two or three invoices exactly.
4. **Amount and date only.** No name and no invoice number, but exactly one open invoice fits.
   These always go to **To check**.

Every match records which rule placed it and why, so nothing is a black box.
"""
    )
