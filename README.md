# Recon: match bank payments to invoices

Upload a bank statement and an invoice list. Recon works out which payment paid which invoice, says why, flags what a person should double-check, shows who still owes money, and drafts the reminder emails.

**Live demo:** https://invoice-reconciler-h8r2jfxauldsmikbn9yjxu.streamlit.app (it opens with sample data, so you can try it without uploading anything).

![Recon: 17 payments came in, 10 reconciled, 4 to check and 3 that don't match any invoice, shown as a tally strip, with the 7 that need a person waiting under Needs you](docs/screenshot.png)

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
- **Has an agent clear what's left.** For every payment that would otherwise need a person, an agent investigates with read-only tools, proposes one action, explains why and drafts the email. A person approves or rejects each proposal.
- **Shows the reconciliation funnel in SQL.** Every run is saved into a small SQLite database, and four queries show how many payments get through without a person, which rule placed them, why the rest need a check, and who owes what by age. The database can be downloaded and opened in any SQL client.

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

- **Rules, not an LLM, decide the matches.** Matching money has to be repeatable and explainable to an auditor. The LLM only plans the agent's investigation of leftover payments and writes friendlier emails, and a person approves everything it proposes.
- **TDS is calculated on the value before GST**, which is how customers in India usually deduct it. The invoice list's taxable-value column is used when present.
- **Fuzzy name matching uses partial matching** (RapidFuzz `partial_ratio`), because banks cut long names short. Words like Pvt, Ltd and LLP are ignored.
- **When in doubt, it asks.** If two invoices fit, it picks the oldest and flags it rather than guessing silently.
- **Designed like a passbook.** Reconciled payments get a tick, ones to check are pencilled in, and ones that match nothing stay as empty red boxes. The font, Atkinson Hyperlegible, was chosen because every digit is unmistakable, and in finance a misread 1 or 7 is a wrong payment.

## The agent: clearing what's left for a person

Recon can't settle every payment on its own. On the sample, 7 of 17 still need a person: 4 matches it isn't sure about and 3 that fit no invoice. The agent works through that list. For each payment it:

1. **Investigates** with tools: the payment and Recon's reason, the customer's invoices, their earlier payments, and read-only SQL on the database described below.
2. **Proposes one action** from a fixed menu (confirm the match, keep the extra as an advance, adjust against an open invoice or refund, ask the customer, not a customer payment) and explains why.
3. **Drafts the email** when the action needs one.
4. **Waits for a person.** Every proposal has Approve and Reject buttons under **Needs you**, the app's first section. Nothing is posted automatically.

On the sample data it proposes an action for all 7:

| Payment | Suggests | Because |
| --- | --- | --- |
| P007 · ₹35,400 | Confirm the match to INV-1009 | Two invoices are for ₹35,400, but only INV-1009 was due when the money came |
| P009 · ₹26,550 | Ask Green Valley Foods to confirm INV-1010 | A cash deposit with no name; only INV-1010 fits the amount |
| P010 · ₹29,500 | Adjust ₹14,160 against INV-1013 and refund ₹15,340 | A duplicate of P001 for INV-1002, while INV-1013 is 22 days overdue |
| P011 · ₹75,000 | Keep ₹4,200 as an advance against INV-1021 | ₹4,200 more than INV-1011's ₹70,800 |
| P012 · ₹1,845 | Not a customer payment | Bank interest |
| P013 · ₹10,000 | Ask Deccan Cold Storage if it's a part payment towards INV-1015 | Less than either open invoice |
| P017 · ₹5,000 | Not a customer payment | A fuel card deposit refunded |

### Two planners, one set of guardrails

- **Gemini** plans the investigation when an API key is set. Through function calling, it decides which tools to call, in what order, and what to propose.
- **Built-in rules** drive the same tools when there's no key, or when the API fails. After one failure the agent stops calling the API for the rest of the run.

The guardrails live in the tools, so they hold for both planners:

- **Read-only data.** SQL runs in SQLite's `query_only` mode behind an authorizer that refuses anything but reads, so no INSERT, UPDATE, DELETE, DROP or PRAGMA gets through.
- **A fixed menu.** Actions come from a list, invoice numbers must belong to that customer, and a payment whose narration names a customer can't be waved off as "not a customer payment".
- **Checked facts.** Every amount and invoice number the model writes in an email must be in that customer's records, otherwise the standard email is used. An explanation that mentions a number the agent never looked up is flagged for the reviewer.
- **A step limit.** If a planner runs out of steps, the payment goes back to a person with everything the agent found.
- **A visible trail.** **How the agent got there** lists every tool call with its arguments and result.

The tests use a fake model that tries to delete data, invents an amount, mentions another customer's invoice and loops without deciding. The guardrails catch each one (`tests/test_agent.py`).

To run it without the app, for example from cron or n8n:

```bash
GEMINI_API_KEY=your-key python scripts/run_agent.py --json > proposals.json
```

## The funnel, in SQL

After matching, Recon writes the run into SQLite (`payments`, `invoices`, `matches`, `match_invoices`, `passes`; see [`sql/schema.sql`](sql/schema.sql)) and reads it back with four plain SQL queries in [`sql/`](sql/). The same tables show up in the app's **Funnel and SQL** section.

On the sample data:

| Step | Payments | Amount | Of received | Of previous step |
| --- | --- | --- | --- | --- |
| 1. Payments received | 17 | ₹9,28,595 | 100% | – |
| 2. Matched to an invoice | 14 | ₹9,11,750 | 82.4% | 82.4% |
| 3. Matched with no check needed | 10 | ₹7,45,300 | 58.8% | 71.4% |

Why the other 7 still need a person ([`sql/review_reasons.sql`](sql/review_reasons.sql)):

| Reason | Payments | Amount |
| --- | --- | --- |
| Invoice number in narration · overpaid | 1 | ₹75,000 |
| Customer name + amount (two invoices fit) | 1 | ₹35,400 |
| Invoice already paid (duplicate) | 1 | ₹29,500 |
| Amount and date only | 1 | ₹26,550 |
| Not matched to any invoice | 3 | ₹16,845 |

Most of what reaches a person is a real exception (an overpayment, a duplicate, two invoices for the same amount) rather than a rule missing an obvious match. Two of the three unmatched payments are bank interest and a refund, so they were never customer payments.

The funnel query uses window functions to get each step's share of the one before it:

```sql
SELECT step, stage, payments,
       ROUND(100.0 * payments / NULLIF(FIRST_VALUE(payments) OVER (ORDER BY step), 0), 1) AS pct_of_received,
       ROUND(100.0 * payments / NULLIF(LAG(payments) OVER (ORDER BY step), 0), 1) AS pct_of_previous_step
FROM steps
ORDER BY step;
```

The other two queries split matches by pass ([`by_pass.sql`](sql/by_pass.sql)) and list what each customer still owes by how overdue it is ([`aging.sql`](sql/aging.sql)). To print all four for your own files, or keep the database:

```bash
python scripts/funnel_report.py --bank statement.csv --invoices invoices.xlsx --db recon.db
sqlite3 recon.db < sql/funnel.sql
```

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

Run the tests (67 of them, covering parsing, every matching rule, the full sample, the SQL funnel and the agent's guardrails):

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
recon/funnel.py            Saves each run to SQLite and runs the funnel queries
recon/agent.py             The agent: tools, guardrails, standard emails, Gemini and rule planners
recon/money.py             Indian number formatting (₹22,36,000)
sql/                       Table schema and the four funnel queries, in plain SQL
sample_data/               Fictional HDFC-style statement and invoice list
scripts/make_sample_data.py  Generates the sample data; each payment is a test case for one rule
scripts/funnel_report.py   Prints the funnel as Markdown tables, optionally saving the database
scripts/run_agent.py       Runs the agent from the command line (text or JSON), for cron or n8n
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
- Approvals under Needs you last only for the session. Next step: save them, and track how many proposals people approve without changes.
- Next step: connect to Tally, Zoho Books or a bank API directly instead of CSV uploads, and send the reminder emails from the app.

## Built with

Python, pandas, RapidFuzz, SQLite, Streamlit and openpyxl, plus Gemini function calling (optional). Developed with AI coding tools.
