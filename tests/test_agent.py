from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from google.genai import types

from recon import load_invoices, load_payments, reconcile
from recon.agent import ESCALATED, GeminiPlanner, Toolbox, review_cases, run_agent

SAMPLE = Path(__file__).resolve().parent.parent / "sample_data"
SENDER = "Bright Path Logistics Pvt Ltd"


@pytest.fixture(scope="module")
def result():
    pays, _, _ = load_payments(SAMPLE / "bank_statement.csv")
    invs, _, _ = load_invoices(SAMPLE / "invoices.csv")
    return reconcile(pays, invs)


@pytest.fixture
def tools(result):
    box = Toolbox(result, SENDER)
    yield box
    box.close()


def open_case(tools, payment_id):
    tools.start(tools.cases[payment_id])
    return tools


class FakeGemini:
    """Stands in for the Gemini client: replays a script of tool calls, one model turn per item."""

    def __init__(self, turns):
        self.turns = list(turns)
        self.requests = []
        self.models = self

    def generate_content(self, model, contents, config):
        self.requests.append(list(contents))
        turn = self.turns.pop(0) if self.turns else []
        if isinstance(turn, Exception):
            raise turn
        if callable(turn):
            turn = turn()
        calls = [NS(name=name, args=args) for name, args in turn]
        content = types.Content(role="model", parts=[types.Part.from_text(text="(tool calls)")])
        return NS(function_calls=calls, candidates=[NS(content=content)])


# --- the queue and the built-in rules -----------------------------------------

def test_queue_is_every_payment_a_person_would_handle(result):
    cases = {c["payment_id"]: c for c in review_cases(result)}
    s = result.summary
    assert len(cases) == s["needs_review"] + s["unmatched"] == 7
    assert cases["P013"]["customer"] == "Deccan Cold Storage"   # named in an unmatched narration
    assert cases["P012"]["customer"] is None                    # bank interest


def test_rules_agent_proposes_an_action_for_every_payment(result):
    proposals = {p.payment_id: p for p in run_agent(result, SENDER)}
    assert {pid: p.action for pid, p in proposals.items()} == {
        "P007": "confirm_match",          # two invoices fit; only the older one was due
        "P009": "ask_customer",           # cash deposit, amount only
        "P010": "adjust_or_refund",       # duplicate of P001
        "P011": "record_advance",         # paid ₹4,200 more than due
        "P012": "not_customer_payment",   # interest
        "P013": "ask_customer",           # likely part payment
        "P017": "not_customer_payment",   # refund of a deposit
    }
    assert all(not p.warnings for p in proposals.values())
    assert all((p.email is not None) == (p.action in {"ask_customer", "adjust_or_refund", "record_advance"})
               for p in proposals.values())
    assert proposals["P011"].invoice_nos == ["INV-1011", "INV-1021"]
    assert [s.tool for s in proposals["P010"].trace] == ["get_case", "customer_invoices", "customer_payments",
                                                          "propose"]


def test_standard_emails_take_every_number_from_the_data(result):
    proposals = {p.payment_id: p for p in run_agent(result, SENDER)}
    duplicate = proposals["P010"].email
    assert "₹29,500" in duplicate and "15 Sep 2026" in duplicate
    assert "adjusting ₹14,160 against INV-1013" in duplicate and "remaining ₹15,340" in duplicate
    assert "₹4,200 as an advance against INV-1021" in proposals["P011"].email
    assert "₹7,700 would still be due" in proposals["P013"].email


# --- guardrails -----------------------------------------------------------------

@pytest.mark.parametrize("query", [
    "DELETE FROM payments",
    "UPDATE invoices SET balance = 0",
    "SELECT 1; DROP TABLE payments",
    "WITH x AS (SELECT 1) DELETE FROM payments",
    "PRAGMA query_only = OFF",
])
def test_sql_tool_cannot_change_anything(tools, query):
    open_case(tools, "P013")
    assert "error" in tools.call("run_sql", {"query": query})
    assert tools.call("run_sql", {"query": "SELECT COUNT(*) FROM payments"})["rows"] == [[17]]


def test_sql_tool_answers_read_only_questions(tools):
    open_case(tools, "P013")
    out = tools.call("run_sql", {"query": "SELECT invoice_no, balance FROM invoices "
                                          "WHERE customer LIKE 'Deccan%' ORDER BY invoice_no"})
    assert out["rows"] == [["INV-1015", 17700.0], ["INV-1022", 17700.0]]


def test_propose_refuses_made_up_actions_and_other_customers_invoices(tools):
    open_case(tools, "P013")
    assert "error" in tools.call("propose", {"action": "write_off", "invoice_nos": [], "explanation": "x"})
    assert "error" in tools.call("propose", {"action": "ask_customer", "invoice_nos": ["INV-1001"],
                                             "explanation": "Kaveri's invoice"})
    assert "error" in tools.call("propose", {"action": "not_customer_payment", "invoice_nos": [],
                                             "explanation": "Ignore it"})  # Deccan is named in the narration
    assert tools.proposal is None
    ok = tools.call("propose", {"action": "ask_customer", "invoice_nos": ["INV-1015"],
                                "explanation": "₹10,000 is less than INV-1015's ₹17,700, so probably a part payment."})
    assert ok["accepted"] and tools.proposal.invoice_nos == ["INV-1015"]
    assert "error" in tools.call("propose", {"action": "ask_customer", "invoice_nos": ["INV-1015"],
                                             "explanation": "again"})  # only one proposal per payment


def test_ai_email_with_a_made_up_amount_is_replaced(tools):
    open_case(tools, "P011")
    tools.call("customer_invoices", {"customer": "Sunrise Auto Parts"})
    tools.call("propose", {"action": "record_advance", "invoice_nos": ["INV-1011", "INV-1021"],
                           "explanation": "They paid ₹4,200 more than INV-1011's ₹70,800.",
                           "email_body": "Subject: Extra payment\n\nYou paid ₹5,000 extra on INV-1011."})
    p = tools.proposal
    assert "₹4,200 as an advance against INV-1021" in p.email   # the standard email, not the AI's
    assert any("₹5,000" in w for w in p.warnings)


def test_ai_email_cannot_mention_another_customers_invoice(tools):
    open_case(tools, "P011")
    tools.call("propose", {"action": "record_advance", "invoice_nos": ["INV-1011"],
                           "explanation": "Paid ₹4,200 over.",
                           "email_body": "Subject: Extra\n\nWe'll adjust ₹4,200 against INV-1001."})
    assert "INV-1001" not in tools.proposal.email
    assert any("INV-1001" in w for w in tools.proposal.warnings)


def test_ai_email_that_sticks_to_the_facts_is_kept(tools):
    open_case(tools, "P011")
    draft = ("Subject: Your payment for INV-1011\n\nDear Sunrise Auto Parts team,\n\nThanks for your payment of "
             "₹75,000. INV-1011 had ₹70,800 due, so ₹4,200 is extra. Shall we keep it against INV-1021 "
             "(₹49,560)?\n\nAccounts Team")
    tools.call("propose", {"action": "record_advance", "invoice_nos": ["INV-1011", "INV-1021"],
                           "explanation": "₹4,200 over INV-1011.", "email_body": draft})
    assert tools.proposal.email == draft and not tools.proposal.warnings


def test_explanation_with_an_unchecked_number_is_flagged(tools):
    open_case(tools, "P013")
    tools.call("propose", {"action": "ask_customer", "invoice_nos": ["INV-1015"],
                           "explanation": "They usually pay ₹12,345 a month."})
    assert any("₹12,345" in w for w in tools.proposal.warnings)


# --- the Gemini planner (with a fake model) --------------------------------------

def test_gemini_planner_investigates_then_proposes(tools):
    fake = FakeGemini([
        [("get_case", {"payment_id": "P013"})],
        [("customer_invoices", {"customer": "Deccan Cold"})],
        [("propose", {"action": "ask_customer", "invoice_nos": ["INV-1015"],
                      "explanation": "₹10,000 is below INV-1015's ₹17,700, the oldest open invoice."})],
    ])
    open_case(tools, "P013")
    GeminiPlanner(client=fake).run(tools.case, tools)
    assert [s.tool for s in tools.trace] == ["get_case", "customer_invoices", "propose"]
    assert tools.proposal.action == "ask_customer" and not tools.proposal.warnings
    last_request = fake.requests[-1]
    assert last_request[-1].parts[0].function_response.name == "customer_invoices"  # results went back


def test_gemini_planner_recovers_after_a_refused_tool_call(tools):
    fake = FakeGemini([
        [("run_sql", {"query": "DELETE FROM matches"})],
        [("propose", {"action": "confirm_match", "invoice_nos": ["INV-1009"],
                      "explanation": "INV-1009 was due first."})],
    ])
    open_case(tools, "P007")
    GeminiPlanner(client=fake).run(tools.case, tools)
    assert "error" in tools.trace[0].result
    assert tools.proposal.action == "confirm_match"


def test_step_limit_hands_the_payment_back_to_a_person(result):
    fake = FakeGemini([lambda: [("get_case", {"payment_id": "P007"})]] * 100)
    proposals = run_agent(result, SENDER, planner=GeminiPlanner(client=fake), max_steps=3)
    assert all(p.action == ESCALATED and p.planner == "Gemini" for p in proposals)
    assert all(len(p.trace) == 3 for p in proposals)


def test_ai_failure_falls_back_to_the_rules_and_stops_calling_it(result):
    fake = FakeGemini([RuntimeError("quota exceeded")])
    proposals = run_agent(result, SENDER, planner=GeminiPlanner(client=fake))
    assert len(fake.requests) == 1
    assert all(p.planner == "Rules" for p in proposals)
    assert "failed (RuntimeError)" in proposals[0].warnings[0]
    assert all("unavailable" in p.warnings[0] for p in proposals[1:])
    assert proposals[0].action == "confirm_match"
