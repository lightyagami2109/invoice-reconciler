"""Generate the demo files in sample_data/.

The data is fictional but shaped like real Indian exports: an HDFC-style
statement with junk lines above the header, NEFT/UPI/RTGS narrations, Indian
digit grouping, mixed date formats and customers who deduct TDS.

Each bank credit below is a deliberate test case for one matching rule.
Run:  python scripts/make_sample_data.py
"""

from __future__ import annotations

import csv
from datetime import date, timedelta
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "sample_data"
GST = 0.18

# (invoice no, customer, invoice date, payment terms in days, taxable value)
INVOICES = [
    ("INV-1001", "Kaveri Textiles Pvt Ltd", date(2026, 9, 2), 30, 50_000),
    ("INV-1002", "Sharma Enterprises", date(2026, 9, 3), 15, 25_000),
    ("INV-1003", "Mehta & Sons Hardware", date(2026, 9, 5), 30, 120_000),
    ("INV-1004", "Lotus Pharma Distributors", date(2026, 9, 6), 30, 40_000),
    ("INV-1005", "Lotus Pharma Distributors", date(2026, 9, 10), 30, 35_000),
    ("INV-1006", "Coastal Agro Exports LLP", date(2026, 9, 11), 30, 200_000),
    ("INV-1007", "Nandi Hills Organics", date(2026, 9, 12), 15, 18_000),
    ("INV-1008", "Indus Tech Solutions Pvt Ltd", date(2026, 9, 15), 30, 75_000),
    ("INV-1009", "Patel Packaging Co", date(2026, 9, 16), 15, 30_000),
    ("INV-1010", "Green Valley Foods", date(2026, 9, 18), 30, 22_500),
    ("INV-1011", "Sunrise Auto Parts", date(2026, 9, 20), 30, 60_000),
    ("INV-1012", "Kaveri Textiles Pvt Ltd", date(2026, 9, 22), 30, 45_000),
    ("INV-1013", "Sharma Enterprises", date(2026, 9, 24), 15, 12_000),
    ("INV-1014", "Mehta & Sons Hardware", date(2026, 9, 26), 30, 80_000),
    ("INV-1015", "Deccan Cold Storage", date(2026, 9, 28), 15, 15_000),
    ("INV-1016", "Coastal Agro Exports LLP", date(2026, 10, 1), 30, 150_000),
    ("INV-1017", "Indus Tech Solutions Pvt Ltd", date(2026, 10, 3), 30, 75_000),
    ("INV-1018", "Nandi Hills Organics", date(2026, 10, 6), 15, 9_500),
    ("INV-1019", "Patel Packaging Co", date(2026, 10, 8), 15, 30_000),
    ("INV-1020", "Green Valley Foods", date(2026, 10, 12), 30, 27_000),
    ("INV-1021", "Sunrise Auto Parts", date(2026, 10, 15), 30, 42_000),
    ("INV-1022", "Deccan Cold Storage", date(2026, 10, 18), 15, 15_000),
    ("INV-1023", "Lotus Pharma Distributors", date(2026, 10, 20), 30, 55_000),
    ("INV-1024", "Kaveri Textiles Pvt Ltd", date(2026, 10, 25), 30, 38_000),
]

# (date, narration, ref, withdrawal, deposit)  -- deposits are the test cases
TRANSACTIONS = [
    (date(2026, 9, 3), "ACH D- BESCOM ELECTRICITY BILL", "000000418820", 8_420, None),
    (date(2026, 9, 5), "NEFT DR-SBIN0040123-RAJ FUELS-DIESEL SEP", "N248260112", 64_500, None),
    (date(2026, 9, 7), "RENT SEP 2026 WAREHOUSE HOSUR RD", "000000000417", 85_000, None),
    # 1. invoice number in narration, exact amount
    (date(2026, 9, 15), "NEFT CR-UTIB0001234-SHARMA ENTERPRISES-INV 1002", "AXN2582614471", None, 29_500),
    # 2. no invoice number; customer name (bank truncated it) + exact amount
    (date(2026, 9, 25), "NEFT CR-HDFC0004521-KAVERI TEXTILES PRIVATE LI", "HDFCN52268121", None, 59_000),
    # 3. invoice number written differently (inv1007), via UPI
    (date(2026, 9, 28), "UPI/CR/627145/nandihills@okicici/inv1007", "627145118820", None, 21_240),
    (date(2026, 9, 30), "SALARY SEP 2026 BULK UPLOAD", "BULK0930", 3_42_000, None),
    # 4. part payment against an invoice
    (date(2026, 10, 3), "RTGS CR-SBIN0012345-MEHTA AND SONS HARDWARE-PART PYMT INV-1003", "SBINR52026100", None, 70_000),
    # 5. one payment settling two invoices; no invoice numbers given
    (date(2026, 10, 7), "NEFT CR-ICIC0006789-LOTUS PHARMA DISTRIBUTORS-SEP BILLS", "ICICN62807714", None, 88_500),
    # 6. customer deducted 2% TDS (on the pre-GST value)
    (date(2026, 10, 9), "IMPS-P2A-9845012345-COASTAL AGRO EXPORTS", "628212045511", None, 2_32_000),
    (date(2026, 10, 10), "GST PMT CHALLAN CPIN 26102900123", "CPIN26102900123", 1_12_340, None),
    # 7. two open invoices for the same amount: matched to the oldest, flagged
    (date(2026, 10, 12), "CHQ DEP-000456-PATEL PACKAGING", "000456", None, 35_400),
    # 8. invoice number in narration, exact amount
    (date(2026, 10, 14), "NEFT CR-KKBK0000958-INDUS TECH SOLUTIONS PVT LTD-INV-1008", "KKBKH26287001", None, 88_500),
    # 9. cash deposit: only the amount fits one invoice -> low confidence
    (date(2026, 10, 16), "CASH DEPOSIT-BRANCH JAYANAGAR", "", None, 26_550),
    # 10. same payment as #1 again -> possible duplicate
    (date(2026, 10, 18), "NEFT CR-UTIB0001234-SHARMA ENTERPRISES-INV 1002", "AXN2629107732", None, 29_500),
    # 11. paid more than the invoice
    (date(2026, 10, 20), "UPI/CR/880012/sunriseauto@ybl/INV-1011", "880012447190", None, 75_000),
    # 12. not a customer payment
    (date(2026, 10, 21), "CREDIT INTEREST CAPITALISED", "", None, 1_845),
    (date(2026, 10, 22), "NEFT DR-HDFC0000060-KRISHNA TYRES-INV KT-554", "N296260981", 41_300, None),
    # 13. names a customer but the amount fits nothing -> unmatched with a hint
    (date(2026, 10, 23), "NEFT CR-YESB0000321-DECCAN COLD STORAGE", "YESBN62960033", None, 10_000),
    # 14. invoice number in narration, exact amount
    (date(2026, 10, 27), "NEFT CR-ICIC0006789-KAVERI TEXTILES PVT LTD-INV-1012", "ICICN63000182", None, 53_100),
    # 15. second payment clears the rest of INV-1003
    (date(2026, 10, 29), "RTGS CR-SBIN0012345-MEHTA AND SONS HARDWARE-INV-1003 BAL", "SBINR52026302", None, 71_600),
    # 16. customer name + exact amount
    (date(2026, 10, 30), "NEFT CR-BARB0VJBANG-GREEN VALLEY FOODS", "BARBN63031445", None, 31_860),
    # 17. not a customer payment
    (date(2026, 10, 31), "IMPS-REFUND-FUEL CARD SECURITY DEPOSIT", "630414552871", None, 5_000),
]

OPENING_BALANCE = 4_86_215.40


def inr(amount: float) -> str:
    """1234567.5 -> '12,34,567.50' (how Indian banks print amounts)."""
    whole, frac = f"{amount:.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups + [tail])
    return f"{whole}.{frac}"


def write_invoices() -> None:
    # Mixed date styles on purpose: exports from different tools disagree.
    styles = ["%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y", "%d %b %Y"]
    path = OUT / "invoices.csv"
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Invoice No.", "Bill To", "Invoice Date", "Due Date", "Taxable Value",
                    "GST @18%", "Grand Total (INR)", "Notes"])
        for k, (no, customer, day, terms, taxable) in enumerate(INVOICES):
            gst = round(taxable * GST, 2)
            style = styles[k % len(styles)]
            total = f"₹{inr(taxable + gst)}" if k % 3 == 0 else inr(taxable + gst)
            notes = "Freight + handling" if k % 5 == 0 else ""
            w.writerow([no, customer, day.strftime(style), (day + timedelta(days=terms)).strftime(style),
                        inr(taxable), inr(gst), total, notes])
            if k == 11:
                w.writerow([""] * 8)  # a stray blank row, as in real exports
    print(f"wrote {path}")


def write_statement() -> None:
    path = OUT / "bank_statement.csv"
    balance = OPENING_BALANCE
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["HDFC BANK LTD"])
        w.writerow(["Statement of account: BRIGHT PATH LOGISTICS PVT LTD  A/c No: XXXXXXXX4821"])
        w.writerow(["Statement period: 01/09/2026 to 31/10/2026"])
        w.writerow([])
        w.writerow(["Date", "Narration", "Chq./Ref.No.", "Value Dt", "Withdrawal Amt.", "Deposit Amt.",
                    "Closing Balance"])
        w.writerow(["01/09/26", "OPENING BALANCE", "", "", "", "", inr(balance)])
        for day, narration, ref, debit, credit in TRANSACTIONS:
            balance += (credit or 0) - (debit or 0)
            d = day.strftime("%d/%m/%y")
            w.writerow([d, narration, ref, d, inr(debit) if debit else "", inr(credit) if credit else "",
                        inr(balance)])
        w.writerow([])
        w.writerow(["*** End of statement ***"])
    print(f"wrote {path}")


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    write_invoices()
    write_statement()
