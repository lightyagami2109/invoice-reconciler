import io
from pathlib import Path

import pandas as pd
import pytest

from recon.loaders import (BANK_FIELDS, INVOICE_FIELDS, detect_columns, load_invoices, load_payments,
                           parse_amount, parse_date)

SAMPLE = Path(__file__).resolve().parent.parent / "sample_data"


@pytest.mark.parametrize("raw, expected", [
    ("₹1,23,456.00", 123456.0),
    ("1,234.50", 1234.5),
    ("Rs. 99", 99.0),
    ("500.00 Dr", -500.0),
    ("(1,200)", -1200.0),
    ("-75", -75.0),
    ("", None),
    ("nan", None),
    (None, None),
    (42, 42.0),
])
def test_parse_amount(raw, expected):
    assert parse_amount(raw) == expected


@pytest.mark.parametrize("raw, expected", [
    ("05/10/26", "2026-10-05"),       # day first, like Indian statements
    ("05-10-2026", "2026-10-05"),
    ("2026-09-07", "2026-09-07"),     # ISO stays ISO
    ("06 Sep 2026", "2026-09-06"),
])
def test_parse_date(raw, expected):
    assert parse_date(raw) == pd.Timestamp(expected)


def test_detect_columns_prefers_exact_names():
    cols = ["Date", "Narration", "Chq./Ref.No.", "Value Dt", "Withdrawal Amt.", "Deposit Amt.", "Closing Balance"]
    mapping = detect_columns(cols, BANK_FIELDS)
    assert mapping["date"] == "Date"
    assert mapping["credit"] == "Deposit Amt."
    assert mapping["debit"] == "Withdrawal Amt."
    assert mapping["amount"] is None  # 'Closing Balance' must not be taken as the amount


def test_taxable_value_is_not_mistaken_for_total():
    mapping = detect_columns(["Bill No", "Party Name", "Taxable Amount", "Total Amount"], INVOICE_FIELDS)
    assert mapping["taxable_value"] == "Taxable Amount"
    assert mapping["amount"] == "Total Amount"


def test_sample_statement_skips_junk_lines_and_keeps_only_credits():
    payments, table, mapping = load_payments(SAMPLE / "bank_statement.csv")
    assert mapping["description"] == "Narration"
    assert len(payments) == 17
    assert (payments["amount"] > 0).all()
    assert "OPENING BALANCE" not in payments["description"].values
    assert payments["payment_id"].iloc[0] == "P001"


def test_sample_invoices_parse_mixed_formats():
    invoices, _, _ = load_invoices(SAMPLE / "invoices.csv")
    assert len(invoices) == 24  # stray blank row dropped
    first = invoices.set_index("invoice_no").loc["INV-1001"]
    assert first["amount"] == 59000.0          # '₹59,000.00'
    assert first["taxable_value"] == 50000.0
    assert invoices["invoice_date"].notna().all()


def test_missing_due_date_assumes_30_days():
    csv = "Invoice,Customer,Date,Amount\nA-1,Acme Traders,01/09/2026,1000\n"
    invoices, _, _ = load_invoices(io.BytesIO(csv.encode()), filename="x.csv")
    assert invoices.loc[0, "due_date"] == pd.Timestamp("2026-10-01")


def test_reads_excel(tmp_path):
    df = pd.DataFrame({"Invoice No": ["INV-1"], "Client": ["Acme"], "Invoice Date": ["01-09-2026"],
                       "Grand Total": ["1,180.00"]})
    path = tmp_path / "invoices.xlsx"
    df.to_excel(path, index=False)
    invoices, _, _ = load_invoices(path)
    assert invoices.loc[0, "amount"] == 1180.0
    assert invoices.loc[0, "customer"] == "Acme"


def test_signed_amount_column_keeps_only_money_in():
    csv = "Txn Date,Description,Amount\n01/10/2026,UPI from Acme,500\n02/10/2026,Rent,-900\n"
    payments, _, _ = load_payments(io.BytesIO(csv.encode()), filename="s.csv")
    assert payments["amount"].tolist() == [500.0]
