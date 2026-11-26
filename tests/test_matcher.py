from pathlib import Path

import openpyxl
import io
import pandas as pd
import pytest

from recon import Settings, load_invoices, load_payments, reconcile
from recon.matcher import HIGH, LOW, MEDIUM, clean_name, invoice_pattern
from recon.money import fmt_inr
from recon.report import build_excel

SAMPLE = Path(__file__).resolve().parent.parent / "sample_data"


def payments(*rows):
    df = pd.DataFrame(rows, columns=["date", "description", "amount"])
    df["date"] = pd.to_datetime(df["date"])
    df["reference"] = ""
    df.insert(0, "payment_id", [f"P{i:03d}" for i in range(1, len(df) + 1)])
    return df


def invoices(*rows):
    df = pd.DataFrame(rows, columns=["invoice_no", "customer", "invoice_date", "due_date", "taxable_value", "amount"])
    df["invoice_date"] = pd.to_datetime(df["invoice_date"])
    df["due_date"] = pd.to_datetime(df["due_date"])
    return df


# --- building blocks --------------------------------------------------------

@pytest.mark.parametrize("text", ["INV-1042", "inv1042", "PAID INV 1042 THX", "INV/01042", "UPI/x@ok/inv1042"])
def test_invoice_pattern_finds_variants(text):
    assert invoice_pattern("INV-1042").search(text)


@pytest.mark.parametrize("text", ["INV-10421", "INV-104", "XINV-1042", "PINV1042"])
def test_invoice_pattern_rejects_near_misses(text):
    assert not invoice_pattern("INV-1042").search(text)


def test_clean_name_drops_company_noise():
    assert clean_name("M/s Mehta & Sons Pvt. Ltd.") == "MEHTA AND SONS"


def test_fmt_inr_uses_indian_grouping():
    assert fmt_inr(2236000) == "₹22,36,000"
    assert fmt_inr(1234.5) == "₹1,234.50"
    assert fmt_inr(999) == "₹999"


# --- each rule on its own ---------------------------------------------------

def test_tds_is_computed_on_value_before_gst():
    inv = invoices(("INV-1", "Coastal Agro Exports LLP", "2026-09-01", "2026-10-01", 200000, 236000))
    pay = payments(("2026-09-20", "IMPS-COASTAL AGRO EXPORTS", 232000))  # 236000 - 2% of 200000
    r = reconcile(pay, inv)
    m = r.matches.iloc[0]
    assert m["tds"] == 4000 and m["confidence"] == HIGH and "2% TDS" in m["rule"]
    assert r.invoices.loc[0, "status"] == "Paid"


def test_one_payment_for_two_invoices():
    inv = invoices(("A-1", "Lotus Pharma", "2026-09-01", "2026-10-01", None, 47200),
                   ("A-2", "Lotus Pharma", "2026-09-05", "2026-10-05", None, 41300),
                   ("A-3", "Lotus Pharma", "2026-09-06", "2026-10-06", None, 12000))
    pay = payments(("2026-09-25", "NEFT LOTUS PHARMA SEP BILLS", 88500))
    m = reconcile(pay, inv).matches.iloc[0]
    assert m["invoice_nos"] == "A-1, A-2" and m["confidence"] == HIGH


def test_duplicate_payment_is_flagged_not_applied():
    inv = invoices(("INV-7", "Acme Traders", "2026-09-01", "2026-09-30", None, 5000))
    pay = payments(("2026-09-10", "NEFT ACME INV-7", 5000), ("2026-09-12", "NEFT ACME INV-7", 5000))
    r = reconcile(pay, inv)
    dup = r.matches.iloc[1]
    assert dup["rule"] == "Invoice already paid" and dup["confidence"] == LOW and dup["applied"] == 0


def test_two_invoices_same_amount_picks_oldest_and_asks():
    inv = invoices(("P-1", "Patel Packaging Co", "2026-09-01", "2026-09-15", None, 35400),
                   ("P-2", "Patel Packaging Co", "2026-09-20", "2026-10-05", None, 35400))
    m = reconcile(payments(("2026-09-25", "CHQ DEP PATEL PACKAGING", 35400)), inv).matches.iloc[0]
    assert m["invoice_nos"] == "P-1" and m["confidence"] == MEDIUM


def test_amount_only_needs_review_and_ambiguous_amount_is_left_alone():
    inv = invoices(("G-1", "Green Valley Foods", "2026-09-01", "2026-10-01", None, 26550),
                   ("X-1", "Alpha", "2026-09-01", "2026-10-01", None, 1000),
                   ("X-2", "Beta", "2026-09-01", "2026-10-01", None, 1000))
    pay = payments(("2026-09-20", "CASH DEPOSIT", 26550), ("2026-09-21", "CASH DEPOSIT", 1000))
    r = reconcile(pay, inv)
    assert r.matches.iloc[0]["confidence"] == LOW
    assert len(r.unmatched_payments) == 1
    assert "2 open invoices" in r.unmatched_payments.iloc[0]["hint"]


def test_payment_long_after_due_date_is_not_guessed():
    inv = invoices(("G-1", "Green Valley Foods", "2026-01-01", "2026-01-31", None, 26550))
    r = reconcile(payments(("2026-10-20", "CASH DEPOSIT", 26550)), inv, Settings(days_after_due=60))
    assert r.matches.empty


# --- the full sample, end to end --------------------------------------------

EXPECTED = {
    # payment: (invoices, confidence, words in rule)
    "P001": ("INV-1002", HIGH, "Invoice number"),
    "P002": ("INV-1001", HIGH, "Customer name + amount"),        # bank truncated the name
    "P003": ("INV-1007", HIGH, "Invoice number"),                # typed as inv1007
    "P004": ("INV-1003", HIGH, "part payment"),
    "P005": ("INV-1004, INV-1005", HIGH, "several invoices"),
    "P006": ("INV-1006", HIGH, "2% TDS"),
    "P007": ("INV-1009", MEDIUM, "Customer name + amount"),      # two invoices for 35,400
    "P008": ("INV-1008", HIGH, "Invoice number"),
    "P009": ("INV-1010", LOW, "Amount and date only"),           # cash deposit
    "P010": ("INV-1002", LOW, "already paid"),                   # duplicate of P001
    "P011": ("INV-1011", MEDIUM, "overpaid"),
    "P014": ("INV-1012", HIGH, "Invoice number"),
    "P015": ("INV-1003", HIGH, "Invoice number"),                # clears the rest of INV-1003
    "P016": ("INV-1020", HIGH, "Customer name + amount"),
}


@pytest.fixture(scope="module")
def sample_result():
    pays, _, _ = load_payments(SAMPLE / "bank_statement.csv")
    invs, _, _ = load_invoices(SAMPLE / "invoices.csv")
    return reconcile(pays, invs)


def test_sample_every_payment_lands_where_expected(sample_result):
    got = sample_result.matches.set_index("payment_id")
    assert set(got.index) == set(EXPECTED)
    for pid, (nos, confidence, rule_words) in EXPECTED.items():
        assert got.loc[pid, "invoice_nos"] == nos, pid
        assert got.loc[pid, "confidence"] == confidence, pid
        assert rule_words in got.loc[pid, "rule"], pid
    assert sorted(sample_result.unmatched_payments["payment_id"]) == ["P012", "P013", "P017"]


def test_sample_hint_points_at_likely_customer(sample_result):
    hint = sample_result.unmatched_payments.set_index("payment_id").loc["P013", "hint"]
    assert "Deccan Cold Storage" in hint and "part-payment" in hint


def test_sample_totals_add_up(sample_result):
    s = sample_result.summary
    assert s["auto_matched"] + s["needs_review"] + s["unmatched"] == s["payments"] == 17
    inv = sample_result.invoices
    # every rupee invoiced is either received, deducted as TDS, or still outstanding
    assert inv["amount"].sum() == pytest.approx(inv["received"].sum() + inv["tds"].sum() + inv["balance"].sum())
    assert s["overdue_invoices"] == 5


def test_excel_report_has_all_sheets(sample_result):
    book = openpyxl.load_workbook(io.BytesIO(build_excel(sample_result, "Test Co")))
    assert book.sheetnames == ["Summary", "Matched", "Needs review", "Unmatched payments", "Open invoices",
                               "All invoices"]
    assert book["Matched"].max_row == 1 + 10
