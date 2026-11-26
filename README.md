# Recon: match bank payments to invoices

Upload a bank statement and an invoice list. Recon works out which payment paid which invoice, says why, flags what a person should double-check, shows who still owes money, and drafts the reminder emails.

**Live demo:** https://invoice-reconciler-h8r2jfxauldsmikbn9yjxu.streamlit.app (it opens with sample data, so you can try it without uploading anything).

![Recon: 17 payments came in, 10 reconciled, 4 to check and 3 that don't match any invoice, shown as a tally strip](docs/screenshot.png)

## The problem

At most small businesses, someone opens the bank statement and the invoice list side by side every month and ticks off payments by hand. It's slow because real payments are messy:

- Narrations are cryptic and cut short: `NEFT CR-HDFC0004521-KAVERI TEXTILES PRIVATE LI`
- Customers type the invoice number their own way (`inv1007`, `INV 1002`) or leave it out
- One payment covers two invoices, or an invoice gets paid in two parts
- Customers deduct TDS and pay the net amount
- Someone pays the same invoice twice

Miss one, and you end up chasing a customer who already paid, or never chasing one who didn't.

## What it does

- **Reads exports as they are.** Junk lines above the header, `₹1,23,456.00`, `500.00 Dr`, mixed date formats, CSV or Excel. It guesses which column is which, and you can correct it.
- **Matches every incoming payment** and records the rule it used and the reason in plain English.
- **Separates certain from uncertain.** Confident matches go through. Anything doubtful (duplicates, overpayments, guesses on amount alone) goes to a short review list.
- **Shows what's still owed**, with days overdue and aging buckets.
- **Drafts reminder emails** for overdue customers. A template always works. With a Gemini API key, an LLM can reword it, but the invoice numbers and amounts are passed in as fixed facts, so the AI only changes the wording.
- **Exports an Excel report** with one sheet per bucket, ready to send to an accountant.

## How the matching works

Each payment goes through four passes, strongest evidence first. Once a payment is placed, weaker rules never touch it again.

| Pass | Evidence | Confidence |
| --- | --- | --- |
| 1. Invoice number | The narration contains the invoice number, however it was typed | High |
| 2. Name + amount | The narration names the customer, and the amount equals an open invoice (or the invoice minus TDS) | High (Medium if the name match is loose or two invoices fit) |
| 3. Name + several invoices | One payment equals the sum of 2–3 of that customer's open invoices | High |
| 4. Amount only | No name or number, but exactly one open invoice fits the amount and date | Low, always reviewed |

Pass 1 also catches **part payments**, **overpayments**, **TDS deductions** and **payments for invoices that are already paid**. Payments that match nothing get a hint, such as "Names Deccan Cold Storage, who owes ₹35,400 … may be a part-payment".

On the sample data (17 payments), Recon matches 10 automatically, sends 4 for review, and leaves 3 unmatched. Two of those are interest and a refund, so they aren't customer payments.

### Design decisions

- **Rules, not an LLM, decide the matches.** Matching money has to be repeatable and explainable to an auditor. The LLM is only used to write friendlier emails.
- **TDS is calculated on the value before GST**, which is how customers in India usually deduct it. The invoice list's taxable-value column is used when present.
- **Fuzzy name matching uses partial matching** (RapidFuzz `partial_ratio`), because banks cut long names short. Words like Pvt, Ltd and LLP are ignored.
- **When in doubt, it asks.** If two invoices fit, it picks the oldest and flags it rather than guessing silently.
- **Designed like a passbook.** Reconciled payments get a tick, ones to check are pencilled in, and ones that match nothing stay as empty red boxes. The font, Atkinson Hyperlegible, was chosen because every digit is unmistakable, and in finance a misread 1 or 7 is a wrong payment.

## Run it locally

Needs Python 3.11+ (3.12 recommended, and pick 3.12 when deploying).

**On a Mac, the quick way:** run `bash run.command` from this folder (or double-click `run.command`). The first run installs the packages into `.venv`, and every run opens the app in your browser.

**Any OS, step by step:**

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
streamlit run app.py
```

Run the tests (42 of them, covering parsing, every matching rule and the full sample):

```bash
pip install pytest
pytest
```

## Use your own files

| File | Needs | Optional |
| --- | --- | --- |
| Bank statement | Date, narration, deposit/credit amount (or one signed amount column) | Reference / UTR number |
| Invoice list | Invoice number, customer, total amount | Invoice date, due date (30 days assumed), taxable value (for TDS) |

## Project structure

```
app.py                     Streamlit page: layout, sidebar, tabs
ui.py                      Tally strip, ledger rows and "who owes you" bars (HTML + CSS)
static/fonts/              Atkinson Hyperlegible Next, bundled so the app works offline
recon/loaders.py           Reads messy CSV/Excel, finds the header row, detects columns, parses ₹ and dates
recon/matcher.py           The four matching passes and the result summary
recon/reminders.py         Overdue grouping, email template, optional Gemini rewording
recon/report.py            Display tables and the Excel export
recon/money.py             Indian number formatting (₹22,36,000)
sample_data/               Fictional HDFC-style statement and invoice list
scripts/make_sample_data.py  Generates the sample data; each payment is a test case for one rule
tests/                     pytest suite
```

## Deploy it free (Streamlit Community Cloud)

1. Push this folder to a public GitHub repo.
2. Go to [share.streamlit.io](https://share.streamlit.io), choose **Create app**, pick the repo, and set the main file to `app.py`.
3. Optional: in the app's **Settings → Secrets**, add `GEMINI_API_KEY = "your-key"` to enable AI rewording.
4. Paste the app's link at the top of this README.

## Limitations and next steps

- Handles money coming in (receivables) from one bank account per run. Vendor payments are ignored.
- Doesn't learn yet. Next step: when someone confirms "this narration is this customer", remember it for next month.
- Next step: connect to Tally, Zoho Books or a bank API directly instead of CSV uploads, and send the reminder emails from the app.

## Built with

Python, pandas, RapidFuzz, Streamlit and openpyxl, plus Gemini (optional). Developed with AI coding tools.
