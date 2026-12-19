"""Recon: match bank payments to invoices, see who still owes what, draft the follow-ups.

Run:  streamlit run app.py
"""

from __future__ import annotations

import io
import os
import sqlite3
from pathlib import Path

import pandas as pd
import streamlit as st

import ui
from recon import (BANK_FIELDS, INVOICE_FIELDS, Settings, detect_columns, normalize_invoices,
                   normalize_payments, read_table, reconcile)
from recon.agent import ESCALATED, GeminiPlanner, Proposal, run_agent
from recon.funnel import QUERIES, database_bytes, funnel_tables, read_sql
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

    with st.expander("AI with Gemini (optional)"):
        api_key = secret_key()
        if api_key:
            st.caption("Gemini key loaded from settings.")
        else:
            api_key = st.text_input("Gemini API key", type="password",
                                    help="Rewords reminder emails and lets the agent plan its investigation. Never saved.")
        st.caption("Reminder emails send Gemini only the overdue invoices for the customer you pick. The agent "
                   "sends the payments it works on and what it looks up in your data, up to 25 rows at a time.")

    st.caption("[Source code on GitHub](https://github.com/lightyagami2109/invoice-reconciler)")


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

# ---------------------------------------------------------------------------
# The agent's suggestions for every payment a person would otherwise handle.
# Worked out before the sections so the "Needs you" label can show what's left.
# ---------------------------------------------------------------------------

to_clear = s["needs_review"] + s["unmatched"]
use_ai = bool(api_key) and st.session_state.get("use_gemini", True)
run_key = "agent::" + "|".join(map(str, [source, bank[1], invoices[1], len(bank[0]), len(invoices[0]),
                                        tolerance, threshold, days_after, tds_labels, company, use_ai]))
if to_clear and not use_ai and run_key not in st.session_state:
    st.session_state[run_key] = run_agent(result, company)
proposals = st.session_state.get(run_key)
decisions = st.session_state.setdefault(f"{run_key}::decisions", {})
waiting = [p for p in proposals if p.payment_id not in decisions] if proposals else None
unmatched_ids = set(result.unmatched_payments["payment_id"])
kinds = {pid: "miss" if pid in unmatched_ids else "check"
         for pid in list(result.needs_review["payment_id"]) + list(unmatched_ids)}

reminders = overdue_by_customer(result.open_invoices)
needs_tab, done_tab, owed_tab, sql_tab = st.tabs([
    f"Needs you ({len(waiting) if waiting is not None else to_clear})",
    f"Reconciled ({s['auto_matched']})",
    f"Who owes you ({s['open_invoices']})",
    "Funnel and SQL",
])

match_columns = {
    "Date": DATE, "Received (₹)": MONEY, "Applied (₹)": MONEY, "TDS (₹)": MONEY, "Excess (₹)": MONEY,
    "Narration": st.column_config.TextColumn(width="medium"),
    "Why": st.column_config.TextColumn(width="large"),
}
match_order = ["Date", "Received (₹)", "Invoices", "Customer", "Matched by", "Why", "TDS (₹)",
               "Excess (₹)", "Narration", "Payment"]


def decide(payment_id: str, decision: str | None) -> None:
    if decision:
        decisions[payment_id] = decision
    else:
        decisions.pop(payment_id, None)
    st.rerun()


def show_proposal(p: Proposal) -> None:
    """One payment the agent worked on, as a passbook entry with its email, its steps and the decision."""
    decision = decisions.get(p.payment_id)
    state = ("done" if decision in ui.DONE else "rejected" if decision == ui.REJECTED
             else kinds.get(p.payment_id, "check"))
    with st.container(key=f"rc-card-{state}-{p.payment_id}"):
        st.html(ui.proposal_entry(p, kinds.get(p.payment_id, "check"), decision))
        for warning in p.warnings:
            st.warning(warning, icon=":material/shield:")
        if p.email:
            with st.expander("Email draft"):
                st.code(p.email, language=None, wrap_lines=True)
        with st.expander(f"How the agent got there ({len(p.trace)} steps, {p.planner})"):
            for n, step in enumerate(p.trace, start=1):
                args = ", ".join(f"{k}={v!r}" for k, v in step.args.items() if k != "email_body")
                st.markdown(f"{n}. `{step.tool}({args})`")
                st.json(step.result, expanded=False)

        key = f"{run_key}::{p.payment_id}"
        buttons = st.columns([1, 1, 3])
        if decision:
            if buttons[0].button("Undo", key=f"{key}::undo", icon=":material/undo:"):
                decide(p.payment_id, None)
        elif p.action == ESCALATED:
            if buttons[0].button("I’ve handled it", key=f"{key}::handled", icon=":material/check:"):
                decide(p.payment_id, "handled")
        else:
            if buttons[0].button("Approve", key=f"{key}::approve", type="primary", icon=":material/check:"):
                decide(p.payment_id, "approved")
            if buttons[1].button("Reject", key=f"{key}::reject", icon=":material/close:"):
                decide(p.payment_id, "rejected")


with needs_tab:
    if not to_clear:
        st.success("Nothing needs you. Every payment matched an invoice with confidence.")
    else:
        st.caption(f"The agent looked at the {to_clear} payments Recon couldn’t settle on its own and suggests "
                   "what to do with each. It only reads your data; nothing is posted until you approve it.")
        if api_key:
            st.toggle("Let Gemini plan the investigation", value=True, key="use_gemini")
        if use_ai and st.button("Run the agent with Gemini", type="primary", icon=":material/smart_toy:"):
            with st.spinner("Working through the payments..."):
                try:
                    st.session_state[run_key] = run_agent(result, company, planner=GeminiPlanner(api_key))
                except Exception as err:  # e.g. the google-genai package is missing
                    st.warning(f"Gemini couldn’t start ({type(err).__name__}), so the built-in rules ran instead.")
                    st.session_state[run_key] = run_agent(result, company)
            st.rerun()

        if not proposals:
            st.info("Run the agent to get a suggestion for each payment, or switch Gemini off to use the "
                    "built-in rules.")
        else:
            st.html(ui.queue_head(proposals, decisions, kinds))
            planner = "Gemini" if any(p.planner == "Gemini" for p in proposals) else "the built-in rules"
            hint = "" if api_key else " Add a Gemini API key in the sidebar to let an LLM plan them instead."
            st.caption(f"Suggestions by {planner}.{hint}")

            done_count = len(proposals) - len(waiting)
            labels = {"waiting": f"Waiting ({len(waiting)})", "done": f"Decided ({done_count})",
                      "all": f"All ({len(proposals)})"}
            view = st.segmented_control("Show", list(labels), format_func=labels.get, default="waiting",
                                        key="queue_view", label_visibility="collapsed") or "waiting"
            shown = {"waiting": waiting, "all": proposals,
                     "done": [p for p in proposals if p.payment_id in decisions]}[view]
            if not shown:
                if view == "waiting":
                    st.success("All clear. Every payment has a decision; open **Decided** to review or undo one.")
                else:
                    st.caption("Nothing decided yet.")
            for proposal in shown:
                show_proposal(proposal)

        with st.expander("Recon’s own notes on these payments, without the agent"):
            if not result.needs_review.empty:
                if len(result.needs_review) <= MAX_LEDGER_ROWS:
                    st.html(ui.check_rows(result.needs_review))
                else:
                    st.dataframe(matches_table(result.needs_review), hide_index=True,
                                 column_config=match_columns, column_order=match_order)
            if not result.unmatched_payments.empty:
                if len(result.unmatched_payments) <= MAX_LEDGER_ROWS:
                    st.html(ui.miss_rows(result.unmatched_payments))
                else:
                    st.dataframe(unmatched_table(result.unmatched_payments), hide_index=True,
                                 column_config={"Date": DATE, "Received (₹)": MONEY,
                                                "What we found": st.column_config.TextColumn(width="large")})

with done_tab:
    if result.auto_matched.empty:
        st.info("No payment matched with confidence yet. The ones Recon found are under **Needs you**.")
    else:
        st.caption("The narration has the invoice number, or the customer name and amount line up exactly, "
                   "so these need nothing from you.")
        st.dataframe(matches_table(result.auto_matched), hide_index=True, column_config=match_columns,
                     column_order=match_order)

with owed_tab:
    if result.open_invoices.empty:
        st.success("Every invoice is paid.")
    else:
        st.html(ui.owed_by_customer(result))
        with st.expander(f"All {s['open_invoices']} open invoices"):
            st.dataframe(open_invoices_table(result), hide_index=True,
                         column_config={"Invoice date": DATE, "Due date": DATE,
                                        **{c: MONEY for c in ["Total (₹)", "Received (₹)", "TDS (₹)",
                                                              "Balance (₹)"]}})

        st.markdown("**Draft a reminder**")
        if not reminders:
            st.caption("No invoice is overdue yet, so there’s nobody to remind.")
        else:
            customer = st.selectbox("Who to remind", list(reminders), label_visibility="collapsed",
                                    format_func=lambda c: f"{c}: {fmt_inr(reminders[c]['balance'].sum())} overdue")
            rows = reminders[customer]
            draft_key = f"ai_draft::{customer}"
            if st.button("Reword with AI", icon=":material/edit_note:", disabled=not api_key,
                         help=None if api_key else "Add a Gemini API key under AI with Gemini in the sidebar."):
                with st.spinner("Writing the email..."):
                    try:
                        st.session_state[draft_key] = ai_reminder(customer, rows, company, api_key)
                    except Exception as err:  # network, quota, bad key: keep the template
                        st.warning(f"The AI draft didn’t work ({type(err).__name__}), so here’s the standard email.")
            draft = st.session_state.get(draft_key) or template_reminder(customer, rows, company)
            st.code(draft, language=None, wrap_lines=True)
            st.caption("Copy it with the button in the box’s top-right corner.")

with sql_tab:
    st.caption("Every run is saved into a small SQLite database and read back with plain SQL, so you can see "
               "where payments get stuck. The queries live in the sql/ folder.")
    try:
        sql_tables = funnel_tables(result)
    except sqlite3.Error as err:  # e.g. the same invoice number twice in the list
        st.warning(f"Couldn’t build the SQL view ({err}). Check your invoice list for repeated invoice numbers.")
    else:
        sql_columns = {
            **{c: MONEY for c in ["amount", "outstanding", "not_due", "overdue_1_30", "overdue_31_60",
                                  "overdue_60_plus"]},
            "pct_of_received": st.column_config.NumberColumn(format="%.1f%%"),
        }
        # The first step has no previous step: show a dash rather than "None".
        sql_tables["funnel"]["pct_of_previous_step"] = [
            "–" if pd.isna(v) else f"{v:.1f}%" for v in sql_tables["funnel"]["pct_of_previous_step"]]
        for name, title in QUERIES.items():
            st.markdown(f"**{title}**")
            st.dataframe(sql_tables[name], hide_index=True, column_config=sql_columns)
            with st.expander(f"The SQL (sql/{name}.sql)"):
                st.code(read_sql(name), language="sql")
        st.download_button("Download the SQLite database", data=database_bytes(result),
                           file_name=f"recon_{result.as_of:%Y-%m-%d}.db", mime="application/x-sqlite3",
                           icon=":material/database:")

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
   These always go to **Needs you**.

Every match records which rule placed it and why, so nothing is a black box. Payments that land in
**Needs you** then go to the agent, which suggests what to do with each one.
"""
        )
