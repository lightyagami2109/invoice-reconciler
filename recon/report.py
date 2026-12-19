"""Turn a ReconResult into readable tables and a downloadable Excel workbook."""

from __future__ import annotations

import io

import pandas as pd
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .matcher import ReconResult
from .money import fmt_inr

MONEY_FORMAT = '#,##0.00'


def _dates(df: pd.DataFrame, cols: list[str]) -> pd.DataFrame:
    df = df.copy()
    for c in cols:
        df[c] = pd.to_datetime(df[c]).dt.date
    return df


def matches_table(matches: pd.DataFrame) -> pd.DataFrame:
    df = _dates(matches.drop(columns=["match_pass"], errors="ignore"), ["date"])
    return df.rename(columns={
        "payment_id": "Payment", "date": "Date", "description": "Narration", "amount": "Received (₹)",
        "invoice_nos": "Invoices", "customer": "Customer", "applied": "Applied (₹)", "tds": "TDS (₹)",
        "excess": "Excess (₹)", "confidence": "Confidence", "rule": "Matched by", "why": "Why",
    })


def unmatched_table(unmatched: pd.DataFrame) -> pd.DataFrame:
    df = _dates(unmatched, ["date"])
    return df.rename(columns={
        "payment_id": "Payment", "date": "Date", "description": "Narration", "reference": "Ref no.",
        "amount": "Received (₹)", "hint": "What we found",
    })


def invoices_table(invoices: pd.DataFrame) -> pd.DataFrame:
    df = _dates(invoices, ["invoice_date", "due_date"])
    df = df[["invoice_no", "customer", "invoice_date", "due_date", "amount", "received", "tds", "balance",
             "days_overdue", "aging", "status"]]
    return df.rename(columns={
        "invoice_no": "Invoice", "customer": "Customer", "invoice_date": "Invoice date", "due_date": "Due date",
        "amount": "Total (₹)", "received": "Received (₹)", "tds": "TDS (₹)", "balance": "Balance (₹)",
        "days_overdue": "Days overdue", "aging": "Aging", "status": "Status",
    })


def open_invoices_table(result: ReconResult) -> pd.DataFrame:
    df = result.open_invoices.sort_values(["days_overdue", "balance"], ascending=[False, False])
    return invoices_table(df)


def summary_rows(result: ReconResult) -> list[tuple[str, str]]:
    s = result.summary
    return [
        ("Statement up to", result.as_of.strftime("%d %b %Y")),
        ("Payments received", f"{s['payments']} ({fmt_inr(s['payments_total'])})"),
        ("Matched automatically", f"{s['auto_matched']} ({fmt_inr(s['auto_matched_total'])}), "
                                  f"{s['auto_match_rate']:.0%} of payments"),
        ("Matched, needs a check", f"{s['needs_review']} ({fmt_inr(s['needs_review_total'])})"),
        ("Not matched", f"{s['unmatched']} ({fmt_inr(s['unmatched_total'])})"),
        ("Invoices", f"{s['invoices']} ({fmt_inr(s['invoiced_total'])})"),
        ("Still outstanding", f"{s['open_invoices']} invoices ({fmt_inr(s['outstanding'])})"),
        ("Overdue", f"{s['overdue_invoices']} invoices ({fmt_inr(s['overdue'])})"),
        ("TDS deducted by customers", fmt_inr(s["tds_total"])),
    ]


def build_excel(result: ReconResult, company: str = "") -> bytes:
    """Workbook with a summary sheet and one sheet per bucket, ready to send to an accountant."""
    sheets = {
        "Summary": pd.DataFrame(summary_rows(result), columns=["", "Value"]),
        "Matched": matches_table(result.auto_matched),
        "Needs review": matches_table(result.needs_review),
        "Unmatched payments": unmatched_table(result.unmatched_payments),
        "Open invoices": open_invoices_table(result),
        "All invoices": invoices_table(result.invoices),
    }
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        for name, df in sheets.items():
            start = 2 if name == "Summary" else 0
            df.to_excel(writer, sheet_name=name, index=False, startrow=start)
        _style(writer.book, company, result)
    return buffer.getvalue()


def _style(book, company: str, result: ReconResult) -> None:
    header_fill = PatternFill("solid", fgColor="1F3A5F")
    for ws in book.worksheets:
        header_row = 3 if ws.title == "Summary" else 1
        for cell in ws[header_row]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = header_fill
            cell.alignment = Alignment(vertical="center")
        ws.freeze_panes = ws.cell(row=header_row + 1, column=1)
        for col_idx, col_cells in enumerate(ws.iter_cols(min_row=header_row), start=1):
            header = str(col_cells[0].value or "")
            longest = max((len(str(c.value)) for c in col_cells if c.value is not None), default=10)
            width = 60 if header in {"Why", "What we found"} else min(max(longest, len(header)) + 2, 48)
            ws.column_dimensions[get_column_letter(col_idx)].width = width
            for c in col_cells[1:]:
                if "(₹)" in header:
                    c.number_format = MONEY_FORMAT
                elif header.lower().endswith("date"):
                    c.number_format = "dd mmm yyyy"
                if header in {"Why", "What we found", "Narration"}:
                    c.alignment = Alignment(wrap_text=True, vertical="top")
    summary = book["Summary"]
    summary["A1"] = f"Payment reconciliation{' · ' + company if company else ''}"
    summary["A1"].font = Font(bold=True, size=14)
