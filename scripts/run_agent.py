"""Run the Recon agent from the command line, for a scheduler such as cron or n8n.

Sample data:     python scripts/run_agent.py
Your files:      python scripts/run_agent.py --bank statement.csv --invoices invoices.xlsx --company "Your Co"
As JSON:         python scripts/run_agent.py --json > proposals.json

Set GEMINI_API_KEY to let Gemini plan the investigation; without it the built-in rules run.
Nothing is ever posted: the output is a list of proposals for a person to approve.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from recon import load_invoices, load_payments, reconcile  # noqa: E402
from recon.agent import GeminiPlanner, run_agent  # noqa: E402
from recon.money import fmt_inr  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--bank", type=Path, default=ROOT / "sample_data" / "bank_statement.csv")
    parser.add_argument("--invoices", type=Path, default=ROOT / "sample_data" / "invoices.csv")
    parser.add_argument("--company", default="Bright Path Logistics Pvt Ltd")
    parser.add_argument("--json", action="store_true", help="print the proposals as JSON")
    args = parser.parse_args()

    payments, _, _ = load_payments(args.bank)
    invoices, _, _ = load_invoices(args.invoices)
    key = os.getenv("GEMINI_API_KEY", "")
    planner = GeminiPlanner(key) if key else None
    proposals = run_agent(reconcile(payments, invoices), args.company, planner=planner)

    if args.json:
        print(json.dumps([p.to_dict() for p in proposals], indent=2, ensure_ascii=False))
        return
    for p in proposals:
        invoices_part = f" ({', '.join(p.invoice_nos)})" if p.invoice_nos else ""
        print(f"{p.payment_id}  {p.date}  {fmt_inr(p.amount):>10}  {p.customer or '-'}")
        print(f"  Suggests: {p.label}{invoices_part}   [{p.planner}, {len(p.trace)} steps]")
        print(f"  Why: {p.explanation}")
        for warning in p.warnings:
            print(f"  Check: {warning}")
        print()


if __name__ == "__main__":
    main()
