from pathlib import Path

import pandas as pd
import pytest

from recon import load_invoices, load_payments, reconcile
from recon.funnel import QUERIES, database_bytes, funnel_tables, run_query, to_sqlite

SAMPLE = Path(__file__).resolve().parent.parent / "sample_data"


@pytest.fixture(scope="module")
def sample():
    pays, _, _ = load_payments(SAMPLE / "bank_statement.csv")
    invs, _, _ = load_invoices(SAMPLE / "invoices.csv")
    result = reconcile(pays, invs)
    conn = to_sqlite(result)
    yield result, conn
    conn.close()


def test_funnel_steps_match_the_summary(sample):
    result, conn = sample
    s = result.summary
    funnel = run_query(conn, "funnel").set_index("step")
    assert funnel.loc[1, "payments"] == s["payments"] == 17
    assert funnel.loc[2, "payments"] == s["auto_matched"] + s["needs_review"] == 14
    assert funnel.loc[3, "payments"] == s["auto_matched"] == 10
    assert funnel.loc[3, "pct_of_received"] == pytest.approx(100 * 10 / 17, abs=0.1)


def test_every_match_records_the_pass_that_placed_it(sample):
    result, conn = sample
    passes = result.matches.set_index("payment_id")["match_pass"]
    assert (passes["P001"], passes["P002"], passes["P005"], passes["P009"]) == (1, 2, 3, 4)
    by_pass = run_query(conn, "by_pass")
    assert list(by_pass["pass_no"]) == [1, 2, 3, 4]
    assert by_pass["payments"].sum() == len(result.matches)
    assert (by_pass["no_check_needed"] + by_pass["needs_check"]).tolist() == by_pass["payments"].tolist()


def test_review_reasons_cover_every_payment_a_person_has_to_touch(sample):
    result, conn = sample
    s = result.summary
    reasons = run_query(conn, "review_reasons")
    assert reasons["payments"].sum() == s["needs_review"] + s["unmatched"]
    assert reasons.iloc[-1]["reason"] == "Not matched to any invoice"


def test_aging_adds_up_to_what_customers_still_owe(sample):
    result, conn = sample
    aging = run_query(conn, "aging")
    assert aging["outstanding"].sum() == pytest.approx(result.summary["outstanding"])
    buckets = aging[["not_due", "overdue_1_30", "overdue_31_60", "overdue_60_plus"]].sum(axis=1)
    assert buckets.tolist() == pytest.approx(aging["outstanding"].tolist())


def test_one_payment_for_two_invoices_links_both(sample):
    _, conn = sample
    rows = conn.execute("SELECT invoice_no FROM match_invoices WHERE payment_id = 'P005' "
                        "ORDER BY invoice_no").fetchall()
    assert rows == [("INV-1004",), ("INV-1005",)]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_queries_still_run_when_nothing_matches():
    pays = pd.DataFrame({"payment_id": ["P001"], "date": pd.to_datetime(["2026-09-20"]),
                         "description": ["INTEREST CREDIT"], "amount": [12.5], "reference": [""]})
    invs = pd.DataFrame({"invoice_no": ["INV-1"], "customer": ["Acme Traders"],
                         "invoice_date": pd.to_datetime(["2026-09-01"]), "due_date": pd.to_datetime(["2026-09-30"]),
                         "taxable_value": [None], "amount": [5000.0]})
    tables = funnel_tables(reconcile(pays, invs))
    assert set(tables) == set(QUERIES)
    assert tables["funnel"]["payments"].tolist() == [1, 0, 0]
    assert tables["review_reasons"]["reason"].tolist() == ["Not matched to any invoice"]


def test_database_download_is_a_real_sqlite_file(sample):
    result, _ = sample
    assert database_bytes(result).startswith(b"SQLite format 3\x00")
