-- Tables Recon writes after every run (see recon/funnel.py).
-- Dates are stored as ISO text (YYYY-MM-DD) and money as REAL rupees.

DROP TABLE IF EXISTS match_invoices;
DROP TABLE IF EXISTS matches;
DROP TABLE IF EXISTS invoices;
DROP TABLE IF EXISTS payments;
DROP TABLE IF EXISTS passes;

-- The four matching passes, strongest evidence first.
CREATE TABLE passes (
    pass_no INTEGER PRIMARY KEY,
    name    TEXT NOT NULL
);

-- Every incoming payment from the bank statement.
CREATE TABLE payments (
    payment_id  TEXT PRIMARY KEY,
    date        TEXT NOT NULL,
    description TEXT,
    amount      REAL NOT NULL
);

-- Every invoice after reconciliation, with what's still owed.
CREATE TABLE invoices (
    invoice_no   TEXT PRIMARY KEY,
    customer     TEXT NOT NULL,
    invoice_date TEXT,
    due_date     TEXT,
    amount       REAL NOT NULL,
    received     REAL NOT NULL,
    tds          REAL NOT NULL,
    balance      REAL NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('Paid', 'Part-paid', 'Unpaid')),
    days_overdue INTEGER NOT NULL
);

-- One row per payment that Recon placed. Payments with no row here weren't matched.
CREATE TABLE matches (
    payment_id TEXT PRIMARY KEY REFERENCES payments (payment_id),
    match_pass INTEGER NOT NULL REFERENCES passes (pass_no),
    confidence TEXT NOT NULL CHECK (confidence IN ('High', 'Medium', 'Low')),
    rule       TEXT NOT NULL,
    applied    REAL NOT NULL,   -- cash applied to invoices
    tds        REAL NOT NULL,   -- TDS the customer deducted
    excess     REAL NOT NULL,   -- paid more than was due (or a duplicate)
    why        TEXT
);

-- Which invoices each matched payment went to (one payment can settle several).
CREATE TABLE match_invoices (
    payment_id TEXT NOT NULL REFERENCES matches (payment_id),
    invoice_no TEXT NOT NULL REFERENCES invoices (invoice_no),
    PRIMARY KEY (payment_id, invoice_no)
);
