"""Draft payment-reminder emails for customers with overdue invoices.

A plain template always works. If a Gemini API key is available, an LLM can
rewrite it in a warmer tone. The numbers are passed in as fixed facts and the
model is told not to change them, so the AI only touches the wording.
"""

from __future__ import annotations

import pandas as pd

from .money import fmt_inr


def overdue_by_customer(open_invoices: pd.DataFrame) -> dict[str, pd.DataFrame]:
    """Customer -> their overdue invoices, most money owed first."""
    overdue = open_invoices[open_invoices["days_overdue"] > 0]
    groups = {c: g.sort_values("due_date") for c, g in overdue.groupby("customer")}
    return dict(sorted(groups.items(), key=lambda kv: -kv[1]["balance"].sum()))


def _invoice_lines(rows: pd.DataFrame) -> list[str]:
    return [
        f"- {r.invoice_no} dated {r.invoice_date:%d %b %Y}: {fmt_inr(r.balance)} due "
        f"({r.days_overdue} day{'s' if r.days_overdue != 1 else ''} overdue)"
        for r in rows.itertuples()
    ]


def template_reminder(customer: str, rows: pd.DataFrame, sender: str) -> str:
    total = rows["balance"].sum()
    n = len(rows)
    lines = "\n".join(_invoice_lines(rows))
    return (
        f"Subject: Payment reminder: {fmt_inr(total)} outstanding ({n} invoice{'s' if n > 1 else ''})\n\n"
        f"Dear {customer} team,\n\n"
        "Hope you're doing well. As per our records, the following "
        f"invoice{'s are' if n > 1 else ' is'} past the due date:\n\n"
        f"{lines}\n\n"
        f"Total outstanding: {fmt_inr(total)}\n\n"
        "Could you please arrange the payment, or share the payment date and UTR number if it has "
        "already been made? If you have deducted TDS, please send the TDS certificate so we can "
        "update our records.\n\n"
        "Thanks and regards,\n"
        "Accounts Team\n"
        f"{sender}"
    )


def ai_reminder(customer: str, rows: pd.DataFrame, sender: str, api_key: str,
                model: str = "gemini-2.5-flash") -> str:
    """Ask Gemini for a friendlier draft. Raises on any API problem; callers fall back to the template."""
    from google import genai  # imported here so the app runs without the package

    facts = "\n".join(_invoice_lines(rows))
    prompt = (
        "Write a short payment reminder email.\n"
        f"From: the accounts team at {sender}\n"
        f"To: {customer}\n"
        f"Overdue invoices (use these numbers exactly, do not change or round them):\n{facts}\n"
        f"Total outstanding: {fmt_inr(rows['balance'].sum())}\n\n"
        "Tone: polite, warm and clear, Indian business English. Under 150 words. Start with a line "
        "'Subject: ...'. List the invoices. Ask them to pay or share the payment date and UTR if already "
        "paid, and to send the TDS certificate if they deducted TDS. Sign off as 'Accounts Team' and the "
        "company name. No placeholders in square brackets."
    )
    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(model=model, contents=prompt)
    text = (response.text or "").strip()
    if not text:
        raise RuntimeError("Empty response from the model")
    return text
