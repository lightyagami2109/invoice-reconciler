"""Load messy bank statements and invoice lists into one clean, standard shape.

Real exports are never tidy: banks put the account name and period above the
header row, amounts arrive as "₹1,23,456.00" or "500.00 Dr", and every
accounting tool names its columns differently. This module absorbs that mess so
the matching engine only ever sees clean columns.
"""

from __future__ import annotations

import csv
import io
import re
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

# Column names we recognise, per field, most specific first.
# Headers are compared after normalising ("Deposit Amt." -> "deposit amt").
BANK_FIELDS: dict[str, list[str]] = {
    "date": ["date", "txn date", "transaction date", "tran date", "posting date", "value date", "value dt"],
    "description": ["narration", "description", "particulars", "remarks", "details",
                    "transaction details", "transaction remarks"],
    "reference": ["chq ref no", "ref no", "reference", "reference no", "cheque no", "chq no", "utr", "utr no"],
    "credit": ["deposit amt", "deposit", "deposits", "credit", "credit amount", "credit amt",
               "deposit amount", "money in", "cr"],
    "debit": ["withdrawal amt", "withdrawal", "withdrawals", "debit", "debit amount", "debit amt",
              "withdrawal amount", "money out", "dr"],
    "amount": ["amount", "transaction amount", "amt"],
}

INVOICE_FIELDS: dict[str, list[str]] = {
    "invoice_no": ["invoice no", "invoice number", "inv no", "invoice id", "invoice", "bill no",
                   "bill number", "document no", "voucher no"],
    "customer": ["customer", "customer name", "bill to", "client", "client name", "party",
                 "party name", "buyer", "debtor", "account name"],
    # Taxable value is matched before amount so "Taxable Amount" isn't taken as the total.
    "taxable_value": ["taxable value", "taxable amount", "sub total", "subtotal", "basic amount",
                      "amount before tax"],
    "amount": ["grand total", "invoice total", "total amount", "total", "invoice amount",
               "amount due", "net amount", "amount"],
    "invoice_date": ["invoice date", "bill date", "inv date", "document date", "date"],
    "due_date": ["due date", "due on", "payment due", "due"],
}

REQUIRED_BANK = ("date", "description")  # plus credit or amount, checked separately
REQUIRED_INVOICE = ("invoice_no", "customer", "amount")

DEFAULT_PAYMENT_TERMS_DAYS = 30

_DATE_FORMATS = (
    "%d/%m/%Y", "%d/%m/%y", "%d-%m-%Y", "%d-%m-%y", "%d.%m.%Y", "%Y-%m-%d",
    "%Y-%m-%d %H:%M:%S", "%d %b %Y", "%d-%b-%Y", "%d %b %y", "%d-%b-%y", "%d %B %Y", "%b %d, %Y",
)


# ---------------------------------------------------------------------------
# Small parsers
# ---------------------------------------------------------------------------

def normalize_header(text: object) -> str:
    """'Deposit Amt.' -> 'deposit amt'. Makes header matching forgiving."""
    return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()


def parse_amount(value: object) -> float | None:
    """Turn '₹1,23,456.00', '500.00 Dr', '(1,200)' or 'Rs. 99' into a float.

    Returns None for blanks so callers can tell "no amount" from "zero".
    Debit markers ('Dr', brackets, leading minus) make the number negative.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return None if pd.isna(value) else float(value)
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "-", "--"}:
        return None
    negative = text.startswith("-") or (text.startswith("(") and text.endswith(")"))
    if re.search(r"\bdr\.?$", text, re.IGNORECASE):
        negative = True
    # Drop currency markers first so the dot in "Rs. 99" isn't read as a decimal point.
    text = re.sub(r"(?i)\b(rs\.?|inr)\s*|₹", "", text)
    digits = re.sub(r"[^0-9.]", "", text)
    if not digits or digits == ".":
        return None
    try:
        number = float(digits)
    except ValueError:
        return None
    return -number if negative else number


def parse_date(value: object) -> pd.Timestamp | None:
    """Parse one date, assuming day-first like Indian bank statements (05/10/26 = 5 Oct)."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, (pd.Timestamp, datetime)):
        return pd.Timestamp(value)
    text = str(value).strip()
    if not text or text.lower() in {"nan", "nat", "none"}:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return pd.Timestamp(datetime.strptime(text, fmt))
        except ValueError:
            continue
    parsed = pd.to_datetime(text, dayfirst=True, errors="coerce")
    return None if pd.isna(parsed) else parsed


def parse_dates(series: pd.Series) -> pd.Series:
    return pd.to_datetime(series.map(parse_date), errors="coerce")


# ---------------------------------------------------------------------------
# Reading files
# ---------------------------------------------------------------------------

def _read_bytes(source) -> bytes:
    if hasattr(source, "getvalue"):          # Streamlit UploadedFile / BytesIO
        return source.getvalue()
    if hasattr(source, "read"):
        data = source.read()
        if hasattr(source, "seek"):
            source.seek(0)
        return data
    return Path(source).read_bytes()


def _raw_grid(source, filename: str) -> pd.DataFrame:
    """Read every cell as text with no header, so junk rows above the header survive."""
    if filename.lower().endswith((".xlsx", ".xlsm", ".xls")):
        return pd.read_excel(io.BytesIO(_read_bytes(source)), header=None, dtype=str)
    data = _read_bytes(source)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    # csv.reader copes with rows of different lengths; pandas' parser does not.
    rows = list(csv.reader(io.StringIO(text)))
    width = max((len(r) for r in rows), default=0)
    return pd.DataFrame([r + [""] * (width - len(r)) for r in rows], dtype=str)


def find_header_row(grid: pd.DataFrame, fields: dict[str, list[str]], search_rows: int = 30) -> int:
    """Index of the row that looks most like a header (most recognised column names)."""
    best_row, best_score = 0, 0
    for i in range(min(search_rows, len(grid))):
        cells = {normalize_header(c) for c in grid.iloc[i] if str(c).strip() and str(c) != "nan"}
        score = sum(any(_header_matches(cell, syn, exact=False) for cell in cells for syn in syns)
                    for syns in fields.values())
        if score > best_score:
            best_row, best_score = i, score
    return best_row


def read_table(source, fields: dict[str, list[str]], filename: str | None = None) -> pd.DataFrame:
    """Read a CSV/Excel export, find its real header row and drop empty rows/columns."""
    filename = filename or getattr(source, "name", None) or str(source)
    grid = _raw_grid(source, filename)
    if grid.empty:
        return grid
    header_idx = find_header_row(grid, fields)
    headers, seen = [], {}
    for i, h in enumerate(grid.iloc[header_idx]):
        name = str(h).strip() if str(h).strip() and str(h) != "nan" else f"Column {i + 1}"
        seen[name] = seen.get(name, 0) + 1
        headers.append(name if seen[name] == 1 else f"{name} ({seen[name]})")
    table = grid.iloc[header_idx + 1:].copy()
    table.columns = headers
    table = table.replace({"": None, "nan": None})
    table = table.dropna(how="all").dropna(axis=1, how="all")
    return table.reset_index(drop=True)


# ---------------------------------------------------------------------------
# Column detection
# ---------------------------------------------------------------------------

def _header_matches(header: str, synonym: str, exact: bool = True) -> bool:
    if exact:
        return header == synonym
    # Every word of the synonym appears as a whole word in the header,
    # so "cr" matches "cr amount" but not "description".
    return set(synonym.split()) <= set(header.split())


def detect_columns(columns: list[str], fields: dict[str, list[str]]) -> dict[str, str | None]:
    """Guess which column holds each field. Exact names win over partial ones."""
    normalized = {col: normalize_header(col) for col in columns}
    mapping: dict[str, str | None] = {field: None for field in fields}
    used: set[str] = set()
    for exact in (True, False):
        for field, synonyms in fields.items():
            if mapping[field]:
                continue
            for synonym in synonyms:
                hit = next((c for c in columns if c not in used
                            and _header_matches(normalized[c], synonym, exact)), None)
                if hit:
                    mapping[field] = hit
                    used.add(hit)
                    break
    return mapping


# ---------------------------------------------------------------------------
# Normalising into the standard shape
# ---------------------------------------------------------------------------

def normalize_payments(table: pd.DataFrame, mapping: dict[str, str | None]) -> pd.DataFrame:
    """Keep only money coming IN, as: payment_id, date, description, reference, amount."""
    missing = [f for f in REQUIRED_BANK if not mapping.get(f)]
    if not (mapping.get("credit") or mapping.get("amount")):
        missing.append("credit (or amount)")
    if missing:
        raise ValueError(f"Bank statement is missing: {', '.join(missing)}")

    if mapping.get("credit"):
        amounts = table[mapping["credit"]].map(parse_amount)
    else:  # one signed column: positive = money in
        amounts = table[mapping["amount"]].map(parse_amount)

    reference = table[mapping["reference"]] if mapping.get("reference") else pd.Series("", index=table.index)
    out = pd.DataFrame({
        "date": parse_dates(table[mapping["date"]]),
        "description": table[mapping["description"]].fillna("").astype(str).str.strip(),
        "reference": reference.fillna("").astype(str).str.strip(),
        "amount": pd.to_numeric(amounts, errors="coerce"),
    })
    # Opening-balance lines, footers and withdrawals all fall out here.
    out = out[out["date"].notna() & (out["amount"] > 0)].copy()
    out = out.sort_values("date", kind="stable").reset_index(drop=True)
    out.insert(0, "payment_id", [f"P{i:03d}" for i in range(1, len(out) + 1)])
    return out


def normalize_invoices(table: pd.DataFrame, mapping: dict[str, str | None]) -> pd.DataFrame:
    """Standard invoice list: invoice_no, customer, invoice_date, due_date, taxable_value, amount."""
    missing = [f for f in REQUIRED_INVOICE if not mapping.get(f)]
    if missing:
        raise ValueError(f"Invoice list is missing: {', '.join(missing)}")

    def column(field: str) -> pd.Series:
        return table[mapping[field]] if mapping.get(field) else pd.Series(None, index=table.index, dtype=object)

    out = pd.DataFrame({
        "invoice_no": column("invoice_no").fillna("").astype(str).str.strip(),
        "customer": column("customer").fillna("").astype(str).str.strip(),
        "invoice_date": parse_dates(column("invoice_date")),
        "due_date": parse_dates(column("due_date")),
        "taxable_value": pd.to_numeric(column("taxable_value").map(parse_amount), errors="coerce"),
        "amount": pd.to_numeric(column("amount").map(parse_amount), errors="coerce"),
    })
    out = out[(out["invoice_no"] != "") & out["amount"].notna() & (out["amount"] > 0)].copy()
    # No due date column? Assume standard 30-day terms.
    no_due = out["due_date"].isna() & out["invoice_date"].notna()
    out.loc[no_due, "due_date"] = out.loc[no_due, "invoice_date"] + timedelta(days=DEFAULT_PAYMENT_TERMS_DAYS)
    return out.sort_values(["invoice_date", "invoice_no"], kind="stable").reset_index(drop=True)


def load_payments(source, filename: str | None = None, mapping: dict | None = None):
    table = read_table(source, BANK_FIELDS, filename)
    mapping = mapping or detect_columns(list(table.columns), BANK_FIELDS)
    return normalize_payments(table, mapping), table, mapping


def load_invoices(source, filename: str | None = None, mapping: dict | None = None):
    table = read_table(source, INVOICE_FIELDS, filename)
    mapping = mapping or detect_columns(list(table.columns), INVOICE_FIELDS)
    return normalize_invoices(table, mapping), table, mapping
