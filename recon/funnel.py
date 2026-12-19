"""Save a reconciliation into SQLite and read it back as a funnel with plain SQL.

The queries live in sql/ as ordinary .sql files, so they can also be run in any
SQLite client against a saved database:  sqlite3 recon.db < sql/funnel.sql
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pandas as pd

from .matcher import ReconResult

SQL_DIR = Path(__file__).resolve().parent.parent / "sql"

PASSES = {
    1: "Invoice number in narration",
    2: "Customer name + amount",
    3: "Customer name + several invoices",
    4: "Amount and date only",
}

# Query file -> title, in the order they're worth reading.
QUERIES = {
    "funnel": "How far payments get without a person",
    "by_pass": "Which pass placed each payment",
    "review_reasons": "Why payments still need a person",
    "aging": "Who still owes money, and how late",
}


def read_sql(name: str) -> str:
    return (SQL_DIR / f"{name}.sql").read_text(encoding="utf-8")


def _iso_dates(df: pd.DataFrame, cols: list[str]) -> pd.DataFrame:
    df = df.copy()
    for c in cols:
        df[c] = pd.to_datetime(df[c]).dt.strftime("%Y-%m-%d")
    return df


def to_sqlite(result: ReconResult, path: str | Path = ":memory:") -> sqlite3.Connection:
    """Write a ReconResult into the tables in sql/schema.sql and return the open connection."""
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(read_sql("schema"))

    passes = pd.DataFrame(list(PASSES.items()), columns=["pass_no", "name"])

    cols = ["payment_id", "date", "description", "amount"]
    payments = pd.concat([result.matches[cols], result.unmatched_payments[cols]], ignore_index=True)
    payments = _iso_dates(payments, ["date"])

    invoices = result.invoices[["invoice_no", "customer", "invoice_date", "due_date", "amount", "received",
                                "tds", "balance", "status", "days_overdue"]]
    invoices = _iso_dates(invoices, ["invoice_date", "due_date"])

    matches = result.matches[["payment_id", "match_pass", "confidence", "rule", "applied", "tds", "excess",
                              "why"]]

    # "INV-1004, INV-1005" -> one row per invoice, so SQL can join payments to invoices.
    links = result.matches[["payment_id", "invoice_nos"]].copy()
    links["invoice_no"] = links["invoice_nos"].astype(str).str.split(", ")
    links = links.explode("invoice_no")[["payment_id", "invoice_no"]].drop_duplicates()
    links = links[links["invoice_no"].isin(invoices["invoice_no"])]

    # Parent tables first, so every foreign key already has its row.
    for table, df in [("passes", passes), ("payments", payments), ("invoices", invoices),
                      ("matches", matches), ("match_invoices", links)]:
        df.to_sql(table, conn, if_exists="append", index=False)
    conn.commit()
    return conn


def run_query(conn: sqlite3.Connection, name: str) -> pd.DataFrame:
    return pd.read_sql_query(read_sql(name), conn)


def funnel_tables(result: ReconResult) -> dict[str, pd.DataFrame]:
    """Every query in QUERIES, run against a fresh in-memory database."""
    conn = to_sqlite(result)
    try:
        return {name: run_query(conn, name) for name in QUERIES}
    finally:
        conn.close()


def database_bytes(result: ReconResult) -> bytes:
    """The whole SQLite database as a downloadable .db file."""
    conn = to_sqlite(result)
    try:
        return conn.serialize()
    finally:
        conn.close()
