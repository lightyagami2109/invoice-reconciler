"""Print Recon's reconciliation funnel as Markdown tables, using the queries in sql/.

Sample data:        python scripts/funnel_report.py
Your own files:     python scripts/funnel_report.py --bank statement.csv --invoices invoices.xlsx
Keep the database:  python scripts/funnel_report.py --db recon.db   (then: sqlite3 recon.db)
"""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from recon import load_invoices, load_payments, reconcile  # noqa: E402
from recon.funnel import QUERIES, run_query, to_sqlite  # noqa: E402
from recon.money import fmt_inr  # noqa: E402

MONEY = {"amount", "outstanding", "not_due", "overdue_1_30", "overdue_31_60", "overdue_60_plus"}


def cell(column: str, value) -> str:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return "–"
    if column in MONEY:
        return fmt_inr(value)
    if column.startswith("pct_"):
        return f"{value:.1f}%"
    return str(value)


def markdown(df) -> str:
    lines = ["| " + " | ".join(df.columns) + " |", "|" + " --- |" * len(df.columns)]
    for row in df.itertuples(index=False):
        lines.append("| " + " | ".join(cell(c, v) for c, v in zip(df.columns, row)) + " |")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--bank", type=Path, default=ROOT / "sample_data" / "bank_statement.csv")
    parser.add_argument("--invoices", type=Path, default=ROOT / "sample_data" / "invoices.csv")
    parser.add_argument("--db", default=":memory:", help="save the SQLite database to this file")
    args = parser.parse_args()

    payments, _, _ = load_payments(args.bank)
    invoices, _, _ = load_invoices(args.invoices)
    conn = to_sqlite(reconcile(payments, invoices), args.db)
    try:
        for name, title in QUERIES.items():
            print(f"### {title}\n\n{markdown(run_query(conn, name))}\n")
    finally:
        conn.close()
    if args.db != ":memory:":
        print(f"Saved the database to {args.db}")


if __name__ == "__main__":
    main()
