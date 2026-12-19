"""An agent that works through the payments Recon couldn't settle on its own.

Recon leaves two kinds of payment for a person: matches it isn't sure about
(confidence Medium or Low) and payments that fit no invoice. For each one, the
agent investigates with a few read-only tools, proposes one action from a fixed
menu, explains why, and drafts the email to send if one is needed. Nothing is
applied automatically: a person approves or rejects every proposal.

Two planners drive the same tools:
  * GeminiPlanner: an LLM decides which tools to call and what to propose.
  * RulePlanner:   fixed rules, used when there's no API key or the LLM fails.

The guardrails live in the tools, so they hold whichever planner is running:
  * Data access is read-only (SQLite query_only mode plus an authorizer).
  * Actions come from a fixed menu, and invoice numbers must belong to the
    customer. Amounts in the standard emails come from the data, not the model.
  * Every amount and invoice number the model writes is checked against what
    the tools returned. A draft email that fails the check is replaced by the
    standard one; an explanation that fails is flagged for the reviewer.
  * A step limit per payment. If the planner runs out, the payment goes back to
    a person with everything the agent looked up.
"""

from __future__ import annotations

import math
import re
import sqlite3
from dataclasses import dataclass, field

import pandas as pd

from .funnel import to_sqlite
from .matcher import ReconResult, clean_name, name_score
from .money import fmt_inr

ACTIONS = {
    "confirm_match": "Confirm Recon's match",
    "record_advance": "Keep the extra as an advance",
    "adjust_or_refund": "Adjust against an open invoice, or refund",
    "ask_customer": "Ask the customer to confirm",
    "not_customer_payment": "Not a customer payment",
}
NEEDS_EMAIL = {"record_advance", "adjust_or_refund", "ask_customer"}
ESCALATED = "escalated"  # the agent couldn't decide, so a person takes over
MAX_ROWS = 25
NAME_THRESHOLD = 85

_AMOUNT = re.compile(r"(?:₹|\bRs\.?|\bINR)\s*([\d,]+(?:\.\d{1,2})?)|\b(\d{1,3}(?:,\d{2,3})+(?:\.\d{1,2})?)\b",
                     re.IGNORECASE)
_INVOICE_LIKE = re.compile(r"\b[A-Z]{2,}[-/]?\d{2,}\b")

_READ_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
                 getattr(sqlite3, "SQLITE_RECURSIVE", sqlite3.SQLITE_SELECT)}


def _read_only(action, *_):
    """SQLite authorizer: allow reading, refuse everything else (writes, PRAGMA, ATTACH...)."""
    return sqlite3.SQLITE_OK if action in _READ_ACTIONS else sqlite3.SQLITE_DENY


class ToolError(Exception):
    """A tool refused the request. The message goes back to the planner so it can try again."""


@dataclass
class Step:
    tool: str
    args: dict
    result: dict


@dataclass
class Proposal:
    payment_id: str
    date: str
    amount: float
    customer: str | None
    action: str
    invoice_nos: list[str]
    explanation: str
    email: str | None
    planner: str
    trace: list[Step] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return ACTIONS.get(self.action, "Needs a person")

    def to_dict(self) -> dict:
        return {"payment_id": self.payment_id, "date": self.date, "amount": self.amount,
                "customer": self.customer, "action": self.action, "label": self.label,
                "invoice_nos": self.invoice_nos, "explanation": self.explanation, "email": self.email,
                "planner": self.planner, "warnings": self.warnings,
                "steps": [{"tool": s.tool, "args": s.args, "result": s.result} for s in self.trace]}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _plain(value):
    """Make a value safe to hand to an LLM as JSON (no numpy types, NaN or Timestamps)."""
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, pd.Timestamp):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, (int, float)) or hasattr(value, "item"):
        value = value.item() if hasattr(value, "item") else value
        return None if isinstance(value, float) and math.isnan(value) else value
    return str(value)


def _day(iso: str | None) -> str:
    return pd.Timestamp(iso).strftime("%d %b %Y") if iso else ""


def _numbers(obj) -> set[float]:
    """Every number inside a tool result."""
    if isinstance(obj, dict):
        return set().union(*(_numbers(v) for v in obj.values())) if obj else set()
    if isinstance(obj, (list, tuple)):
        return set().union(*(_numbers(v) for v in obj)) if obj else set()
    if isinstance(obj, (int, float)) and not isinstance(obj, bool):
        return {float(obj)}
    return set()


def _invoice_tokens(text: str) -> set[str]:
    return set(_INVOICE_LIKE.findall(str(text).upper()))


def _amounts_in(text: str) -> set[float]:
    found = set()
    for m in _AMOUNT.finditer(str(text or "")):
        digits = (m.group(1) or m.group(2)).replace(",", "")
        if digits:
            found.add(float(digits))
    return found


def _tokens(obj) -> set[str]:
    """Every invoice-like token inside a tool result (for checking explanations)."""
    if isinstance(obj, dict):
        return set().union(*(_tokens(v) for v in obj.values())) if obj else set()
    if isinstance(obj, (list, tuple)):
        return set().union(*(_tokens(v) for v in obj)) if obj else set()
    return _invoice_tokens(obj) if isinstance(obj, str) else set()


def unknown_facts(text: str, numbers: set[float], invoices: set[str]) -> list[str]:
    """Amounts and invoice numbers in `text` that aren't in the allowed sets."""
    problems = []
    for m in _AMOUNT.finditer(text or ""):
        value = float((m.group(1) or m.group(2)).replace(",", "") or 0)
        if value >= 1 and not any(abs(value - n) <= 1 for n in numbers):
            problems.append(fmt_inr(value))
    problems += sorted(t for t in _invoice_tokens(text or "") if t not in invoices)
    return list(dict.fromkeys(problems))


# ---------------------------------------------------------------------------
# The payments waiting for a person
# ---------------------------------------------------------------------------

def review_cases(result: ReconResult) -> list[dict]:
    """Every payment a person would otherwise have to look at, oldest first."""
    customers = sorted(set(result.invoices["customer"]))
    cases = []
    for r in result.needs_review.itertuples():
        cases.append({
            "payment_id": r.payment_id, "date": _plain(r.date), "description": r.description,
            "reference": "", "amount": float(r.amount), "status": "needs_review",
            "confidence": r.confidence, "rule": r.rule, "recon_says": r.why, "customer": r.customer,
            "matched_invoices": [n for n in str(r.invoice_nos).split(", ") if n],
            "applied": float(r.applied), "tds": float(r.tds), "excess": float(r.excess),
        })
    for r in result.unmatched_payments.itertuples():
        reference = str(r.reference) if pd.notna(r.reference) else ""
        text = clean_name(f"{r.description} {reference}")
        named = [c for c in customers if name_score(clean_name(c), text) >= NAME_THRESHOLD]
        cases.append({
            "payment_id": r.payment_id, "date": _plain(r.date), "description": r.description,
            "reference": reference, "amount": float(r.amount), "status": "unmatched",
            "confidence": None, "rule": None, "recon_says": r.hint,
            "customer": named[0] if len(named) == 1 else None, "matched_invoices": [],
            "applied": 0.0, "tds": 0.0, "excess": 0.0,
        })
    return sorted(cases, key=lambda c: (c["date"], c["payment_id"]))


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

SCHEMA_NOTE = ("Tables: payments(payment_id, date, description, amount); "
               "invoices(invoice_no, customer, invoice_date, due_date, amount, received, tds, balance, status, "
               "days_overdue); matches(payment_id, match_pass, confidence, rule, applied, tds, excess, why); "
               "match_invoices(payment_id, invoice_no). Dates are YYYY-MM-DD text, money is in rupees.")

TOOL_SPECS = [
    {"name": "get_case",
     "description": "The payment to resolve: date, narration, amount, and what Recon concluded (rule, "
                    "confidence, reason, matched invoices, customer named in the narration).",
     "parameters": {"type": "object", "properties": {"payment_id": {"type": "string"}},
                    "required": ["payment_id"]}},
    {"name": "customer_invoices",
     "description": "All invoices of a customer (a partial name works): amount, balance still due, status, "
                    "due date and days overdue.",
     "parameters": {"type": "object", "properties": {"customer": {"type": "string"}},
                    "required": ["customer"]}},
    {"name": "customer_payments",
     "description": "Payments already matched to a customer's invoices, with the invoices each one went to.",
     "parameters": {"type": "object", "properties": {"customer": {"type": "string"}},
                    "required": ["customer"]}},
    {"name": "run_sql",
     "description": "Run one read-only SELECT on the reconciliation database and get at most 25 rows. "
                    + SCHEMA_NOTE,
     "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
    {"name": "propose",
     "description": "Finish this payment by proposing one action for a person to approve. Call it exactly once.",
     "parameters": {"type": "object", "properties": {
         "action": {"type": "string", "enum": list(ACTIONS)},
         "invoice_nos": {"type": "array", "items": {"type": "string"},
                         "description": "Invoices the action is about: the one to confirm, the one an advance "
                                        "or adjustment goes against, or the ones to ask about."},
         "explanation": {"type": "string",
                         "description": "Two or three plain sentences for the accountant, citing the evidence."},
         "email_body": {"type": "string",
                        "description": "Optional email to the customer starting with 'Subject:'. Only for "
                                       "record_advance, adjust_or_refund and ask_customer. Leave it out to use "
                                       "the standard email."}},
         "required": ["action", "invoice_nos", "explanation"]}},
]


class Toolbox:
    """The only way a planner can see the data or record a decision."""

    def __init__(self, result: ReconResult, sender: str = ""):
        self.sender = sender or "Accounts Team"
        self.cases = {c["payment_id"]: c for c in review_cases(result)}
        self.customers = sorted(set(result.invoices["customer"]))
        self.conn = to_sqlite(result)
        self.conn.execute("PRAGMA query_only = ON")
        self.conn.set_authorizer(_read_only)
        self.start(None)

    def close(self) -> None:
        self.conn.close()

    def start(self, case: dict | None) -> None:
        """Begin a new payment: fresh trace, no proposal yet."""
        self.case = case
        self.trace: list[Step] = []
        self.proposal: Proposal | None = None
        # Everything the planner has been shown for this payment, to check what it writes against.
        self.seen: set[float] = (_numbers(case) | _amounts_in(case["recon_says"])) if case else set()
        self.seen_tokens: set[str] = _tokens(case) if case else set()

    def call(self, name: str, args: dict) -> dict:
        """Run a tool by name. Errors come back as {"error": ...} so the planner can recover."""
        tools = {"get_case": self.get_case, "customer_invoices": self.customer_invoices,
                 "customer_payments": self.customer_payments, "run_sql": self.run_sql, "propose": self.propose}
        args = dict(args or {})
        if name not in tools:
            result = {"error": f"There is no tool called {name}. Tools: {', '.join(tools)}."}
        else:
            try:
                result = tools[name](**args)
            except ToolError as err:
                result = {"error": str(err)}
            except TypeError as err:
                result = {"error": f"Wrong arguments for {name}: {err}"}
        self.seen |= _numbers(result)
        self.seen_tokens |= _tokens(result)
        self.trace.append(Step(name, args, result))
        return result

    # --- reading ---------------------------------------------------------

    def _rows(self, sql: str, params=()) -> list[dict]:
        cur = self.conn.execute(sql, params)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def _resolve(self, customer: str) -> list[str]:
        wanted = clean_name(customer)
        if not wanted:
            return []
        exact = [c for c in self.customers if clean_name(c) == wanted]
        return exact or [c for c in self.customers if name_score(wanted, clean_name(c)) >= NAME_THRESHOLD
                         or name_score(clean_name(c), wanted) >= NAME_THRESHOLD]

    def get_case(self, payment_id: str) -> dict:
        case = self.cases.get(str(payment_id).strip())
        if case is None:
            raise ToolError(f"{payment_id} isn't waiting for a person. To see a payment that was already "
                            "matched, use customer_payments or run_sql.")
        return {k: _plain(v) if not isinstance(v, list) else v for k, v in case.items()}

    def customer_invoices(self, customer: str) -> dict:
        names = self._resolve(customer)
        if not names:
            raise ToolError(f"No customer matches '{customer}'. Customers: {', '.join(self.customers)}.")
        marks = ", ".join("?" * len(names))
        rows = self._rows("SELECT invoice_no, customer, invoice_date, due_date, amount, received, tds, balance, "
                          f"status, days_overdue FROM invoices WHERE customer IN ({marks}) "
                          "ORDER BY due_date, invoice_no", names)
        return {"customers": names, "invoices": rows}

    def customer_payments(self, customer: str) -> dict:
        names = self._resolve(customer)
        if not names:
            raise ToolError(f"No customer matches '{customer}'. Customers: {', '.join(self.customers)}.")
        marks = ", ".join("?" * len(names))
        rows = self._rows(
            "SELECT p.payment_id, p.date, p.description, p.amount, m.confidence, m.rule, m.applied, m.tds, "
            "m.excess, GROUP_CONCAT(mi.invoice_no, ', ') AS invoices "
            "FROM payments AS p "
            "JOIN matches AS m ON m.payment_id = p.payment_id "
            "JOIN match_invoices AS mi ON mi.payment_id = p.payment_id "
            "JOIN invoices AS i ON i.invoice_no = mi.invoice_no "
            f"WHERE i.customer IN ({marks}) "
            "GROUP BY p.payment_id ORDER BY p.date, p.payment_id", names)
        return {"customers": names, "payments": rows}

    def run_sql(self, query: str) -> dict:
        sql = str(query).strip().rstrip(";").strip()
        if not re.match(r"(?is)^(select|with)\b", sql):
            raise ToolError("Only a single SELECT query is allowed. The data is read-only.")
        try:
            cur = self.conn.execute(sql)
        except sqlite3.Error as err:
            raise ToolError(f"The query didn't run: {err}") from err
        cols = [d[0] for d in cur.description]
        rows = cur.fetchmany(MAX_ROWS + 1)
        return {"columns": cols, "rows": [list(r) for r in rows[:MAX_ROWS]], "truncated": len(rows) > MAX_ROWS}

    # --- deciding --------------------------------------------------------

    def _facts_for(self, customer: str | None) -> tuple[list[dict], list[dict]]:
        if not customer:
            return [], []
        return (self.customer_invoices(customer)["invoices"], self.customer_payments(customer)["payments"])

    def _email_allowed(self, invoices: list[dict], payments: list[dict]) -> tuple[set[float], set[str]]:
        """What a draft email may mention: this payment and this customer's own records, nothing else."""
        case = self.case
        numbers = _numbers(case) | _numbers(invoices) | _numbers(payments)
        open_total = sum(r["balance"] for r in invoices if r["status"] != "Paid")
        numbers |= {open_total} | {abs(a - b) for a in (case["amount"], case["excess"]) for b in numbers if a}
        tokens = {r["invoice_no"].upper() for r in invoices}
        tokens |= _invoice_tokens(case["description"]) | _invoice_tokens(case["reference"])
        return numbers, tokens

    def propose(self, action: str, invoice_nos: list | None = None, explanation: str = "",
                email_body: str | None = None) -> dict:
        case = self.case
        if case is None:
            raise ToolError("There's no payment open. Call get_case first.")
        if self.proposal is not None:
            raise ToolError("You already proposed an action for this payment.")
        if action not in ACTIONS:
            raise ToolError(f"'{action}' isn't an action. Choose one of: {', '.join(ACTIONS)}.")
        customer = case["customer"]
        invoices, payments = self._facts_for(customer)
        known = {r["invoice_no"] for r in invoices} | set(case["matched_invoices"])
        chosen = [str(n).strip() for n in (invoice_nos or []) if str(n).strip()]
        bad = [n for n in chosen if n not in known]
        if bad:
            raise ToolError(f"{', '.join(bad)} isn't an invoice of {customer or 'this payer'}. "
                            f"Their invoices: {', '.join(sorted(known)) or 'none'}.")
        if action == "not_customer_payment" and customer:
            raise ToolError(f"The narration names {customer}, so this is probably their money. Pick another "
                            "action, such as ask_customer.")
        if action in NEEDS_EMAIL and not customer:
            raise ToolError("No customer is named in this payment, so there's nobody to email. Use "
                            "not_customer_payment, or stop and leave it for a person.")
        if action == "confirm_match" and not chosen:
            raise ToolError("confirm_match needs the invoice number to confirm.")
        if not str(explanation).strip():
            raise ToolError("Add an explanation for the person who approves this.")

        warnings = []
        numbers = self.seen | {abs(case["amount"] - n) for n in self.seen}
        if problems := unknown_facts(explanation, numbers, known | self.seen_tokens):
            warnings.append(f"The explanation mentions {', '.join(problems)}, which the agent never looked up. "
                            "Check it before approving.")
        email = None
        if action in NEEDS_EMAIL:
            email = standard_email(action, case, chosen, invoices, payments, self.sender)
            if email_body and str(email_body).strip():
                numbers, tokens = self._email_allowed(invoices, payments)
                if problems := unknown_facts(email_body, numbers, tokens):
                    warnings.append(f"The AI's email mentioned {', '.join(problems)}, which isn't in this "
                                    "customer's records, so the standard email is shown instead.")
                else:
                    email = str(email_body).strip()

        self.proposal = Proposal(payment_id=case["payment_id"], date=case["date"], amount=case["amount"],
                                 customer=customer, action=action, invoice_nos=chosen,
                                 explanation=str(explanation).strip(), email=email, planner="",
                                 warnings=warnings)
        return {"accepted": True, "action": action, "invoice_nos": chosen,
                "note": "Saved for a person to approve. Nothing has been posted."}


# ---------------------------------------------------------------------------
# Standard emails: every number comes from the data
# ---------------------------------------------------------------------------

def _line(r: dict) -> str:
    late = r["days_overdue"]
    when = f"{late} day{'s' if late != 1 else ''} overdue" if late > 0 else f"due {_day(r['due_date'])}"
    return f"- {r['invoice_no']} dated {_day(r['invoice_date'])}: {fmt_inr(r['balance'])} due ({when})"


def standard_email(action: str, case: dict, chosen: list[str], invoices: list[dict], payments: list[dict],
                   sender: str) -> str:
    customer, amount, when = case["customer"], case["amount"], _day(case["date"])
    by_no = {r["invoice_no"]: r for r in invoices}
    open_invs = [r for r in invoices if r["status"] != "Paid"]
    sign = f"\n\nThanks and regards,\nAccounts Team\n{sender}"
    greeting = f"Dear {customer} team,\n\n"

    if action == "record_advance":
        paid_for = case["matched_invoices"][0] if case["matched_invoices"] else ""
        target = next((by_no[n] for n in chosen if n != paid_for and n in by_no), None)
        body = (f"Thank you for your payment of {fmt_inr(amount)} on {when}. {paid_for} had "
                f"{fmt_inr(case['applied'])} due, so {fmt_inr(case['excess'])} was paid over the invoice amount.\n\n")
        if target:
            body += (f"Unless you'd prefer a refund, we'll keep {fmt_inr(case['excess'])} as an advance against "
                     f"{target['invoice_no']} ({fmt_inr(target['balance'])} due on {_day(target['due_date'])}). "
                     "Please reply to let us know.")
        else:
            body += (f"Should we keep {fmt_inr(case['excess'])} as an advance against your next invoice, or "
                     "would you like a refund?")
        return f"Subject: Your payment for {paid_for}: {fmt_inr(case['excess'])} extra\n\n{greeting}{body}{sign}"

    if action == "adjust_or_refund":
        original = case["matched_invoices"][0] if case["matched_invoices"] else ""
        earlier = next((p for p in payments if original in str(p["invoices"]).split(", ")
                        and p["payment_id"] != case["payment_id"] and p["applied"] > 0), None)
        paid_on = f" on {_day(earlier['date'])}" if earlier else ""
        body = (f"We received {fmt_inr(amount)} on {when} for {original}. Our records show {original} was "
                f"already paid in full{paid_on}, so this looks like a duplicate payment.\n\n")
        target = next((by_no[n] for n in chosen if n in by_no and by_no[n]["balance"] > 0), None)
        if target:
            adjust = min(amount, target["balance"])
            rest = round(amount - adjust, 2)
            body += (f"You also have {target['invoice_no']} open ({fmt_inr(target['balance'])} due). We suggest "
                     f"adjusting {fmt_inr(adjust)} against {target['invoice_no']}"
                     + (f" and refunding the remaining {fmt_inr(rest)}" if rest >= 1 else "")
                     + ". Please confirm, or let us know if you'd prefer a full refund.")
        else:
            body += "Would you like a refund, or should we adjust it against your next invoice?"
        return f"Subject: Duplicate payment for {original}: {fmt_inr(amount)}\n\n{greeting}{body}{sign}"

    # ask_customer
    ref = f" (reference {case['reference']})" if case["reference"] else ""
    if case["status"] == "needs_review":
        asked = [n for n in chosen if n in by_no] or case["matched_invoices"]
        if len(asked) > 1:
            lines = "\n".join(_line({**by_no[n], "balance": by_no[n]["amount"]}) for n in asked if n in by_no)
            body = (f"We received {fmt_inr(amount)} from you on {when}{ref}. More than one of your invoices is "
                    f"for this amount:\n\n{lines}\n\nCould you tell us which invoice this payment is for?")
        else:
            inv = by_no.get(asked[0]) if asked else None
            body = (f"We received {fmt_inr(amount)} on {when} ({case['description']}), and we've matched it to "
                    f"{asked[0]} ({fmt_inr(inv['amount'] if inv else amount)}).")
            if case["rule"] == "Amount and date only":
                body += (" The payment details don't show your name or the invoice number, so could you confirm "
                         f"it was from you, for {asked[0]}? A copy of the deposit slip would help.")
            else:
                body += f" Before we update our records, could you confirm this payment was for {asked[0]}?"
        subject = f"Please confirm: payment of {fmt_inr(amount)} on {when}"
    else:
        lines = "\n".join(_line(r) for r in open_invs)
        target = next((by_no[n] for n in chosen if n in by_no), None)
        body = (f"We received {fmt_inr(amount)} from you on {when}{ref}. It doesn't match any single invoice, "
                "so could you tell us which invoice it's for?")
        if target and amount < target["balance"]:
            body += (f" Is it a part payment towards {target['invoice_no']} ({fmt_inr(target['balance'])} due)? "
                     f"If so, {fmt_inr(target['balance'] - amount)} would still be due on it.")
        if lines:
            body += f"\n\nYour open invoices:\n{lines}"
        subject = f"Which invoice is your payment of {fmt_inr(amount)} for?"
    return f"Subject: {subject}\n\n{greeting}{body}{sign}"


# ---------------------------------------------------------------------------
# Planners
# ---------------------------------------------------------------------------

class RulePlanner:
    """Fixed rules that use the same tools as the AI. Works offline and is fully predictable."""

    name = "Rules"

    def run(self, case: dict, tools: Toolbox, max_steps: int = 8) -> None:
        c = tools.call("get_case", {"payment_id": case["payment_id"]})
        customer, amount = c.get("customer"), c["amount"]
        if not customer:
            tools.call("propose", {"action": "not_customer_payment", "invoice_nos": [], "explanation": (
                f"The narration ({c['description']}) names no customer and no invoice, and no open invoice is "
                f"for {fmt_inr(amount)}. It looks like bank interest, a refund or a transfer, so it shouldn't be "
                "matched to an invoice.")})
            return

        invoices = tools.call("customer_invoices", {"customer": customer}).get("invoices", [])
        open_invs = sorted((r for r in invoices if r["status"] != "Paid"), key=lambda r: (r["due_date"] or ""))
        rule, matched = c.get("rule") or "", c.get("matched_invoices") or []

        if c["status"] == "unmatched":
            if not open_invs:
                self._propose(tools, "ask_customer", [], (
                    f"The narration names {customer}, but they have no open invoices, so {fmt_inr(amount)} could "
                    "be an advance or a duplicate. Ask them what it's for before posting it."))
                return
            target = open_invs[0]
            listing = ", ".join(f"{r['invoice_no']} ({fmt_inr(r['balance'])})" for r in open_invs)
            if amount < target["balance"]:
                why = (f"{customer} has {len(open_invs)} open invoice{'s' if len(open_invs) > 1 else ''}: {listing}. "
                       f"{fmt_inr(amount)} is less than {target['invoice_no']}, the oldest, so it's most likely a "
                       "part payment towards it. Ask them to confirm before posting.")
            else:
                why = (f"{customer} has open invoices {listing}, but {fmt_inr(amount)} doesn't add up to any of "
                       "them exactly. Ask which invoices it covers.")
            self._propose(tools, "ask_customer", [target["invoice_no"]], why)
            return

        if "overpaid" in rule:
            paid_for = matched[0]
            later = [r for r in open_invs if r["invoice_no"] not in matched]
            target = later[0] if later else None
            why = (f"{customer} paid {fmt_inr(amount)} against {paid_for}, which had {fmt_inr(c['applied'])} due, "
                   f"so {fmt_inr(c['excess'])} is extra.")
            why += (f" Their next open invoice is {target['invoice_no']} ({fmt_inr(target['balance'])}), so keeping "
                    "the extra as an advance against it is simplest. Email them to confirm."
                    if target else " They have no other open invoice, so ask whether to hold it or refund it.")
            self._propose(tools, "record_advance", [paid_for] + ([target["invoice_no"]] if target else []), why)
            return

        if rule == "Invoice already paid":
            original = matched[0]
            payments = tools.call("customer_payments", {"customer": customer}).get("payments", [])
            earlier = next((p for p in payments if original in str(p["invoices"]).split(", ")
                            and p["payment_id"] != c["payment_id"] and p["applied"] > 0), None)
            target = next((r for r in open_invs if r["days_overdue"] > 0), open_invs[0] if open_invs else None)
            why = f"{original} was already paid in full"
            why += f" by {earlier['payment_id']} on {_day(earlier['date'])}" if earlier else ""
            why += f", so this {fmt_inr(amount)} is a duplicate."
            if target:
                late = f", {target['days_overdue']} days overdue" if target["days_overdue"] > 0 else ""
                why += (f" {customer} still owes {fmt_inr(target['balance'])} on {target['invoice_no']}{late}, so "
                        "adjust the duplicate against it and refund the rest.")
            else:
                why += " They have nothing else open, so refund it or hold it as credit."
            self._propose(tools, "adjust_or_refund", [target["invoice_no"]] if target else [], why)
            return

        if rule.startswith("Customer name + amount"):
            same = sorted((r for r in invoices if abs(r["amount"] - amount) <= 1), key=lambda r: r["due_date"] or "")
            chosen = next((r for r in same if r["invoice_no"] in matched), None)
            others = [r for r in same if r is not chosen]
            if chosen and len(same) == 1:
                self._propose(tools, "confirm_match", [chosen["invoice_no"]], (
                    f"{fmt_inr(amount)} equals {chosen['invoice_no']} exactly and it's {customer}'s only invoice for "
                    f"that amount. Recon only flagged it because the name in the narration was a loose match: "
                    f"{c['recon_says']}"))
                return
            not_yet_due = [r for r in others if (r["due_date"] or "") > c["date"]]
            if chosen and others and len(not_yet_due) == len(others) and (chosen["due_date"] or "") <= c["date"]:
                listing = " and ".join(f"{r['invoice_no']} (due {_day(r['due_date'])})" for r in same)
                self._propose(tools, "confirm_match", [chosen["invoice_no"]], (
                    f"{customer} has {len(same)} invoices for {fmt_inr(amount)}: {listing}. The payment came on "
                    f"{_day(c['date'])}, when {chosen['invoice_no']} was already due and the "
                    f"other{'s were' if len(others) > 1 else ' was'} not, so it almost certainly pays "
                    f"{chosen['invoice_no']}, the match Recon made."))
                return
            if len(same) > 1:
                self._propose(tools, "ask_customer", [r["invoice_no"] for r in same], (
                    f"{customer} has {len(same)} invoices for {fmt_inr(amount)} and nothing in the narration says "
                    "which one this pays. Ask them."))
                return
            self._propose(tools, "ask_customer", matched, (
                f"Recon matched this to {', '.join(matched)} but wasn't sure: {c['recon_says']} Confirm with "
                f"{customer} before posting."))
            return

        if rule == "Amount and date only" and matched:
            self._propose(tools, "ask_customer", [matched[0]], (
                f"{fmt_inr(amount)} matches {matched[0]} from {customer} exactly and the date fits, but the deposit "
                f"({c['description']}) doesn't name anyone. It's the only open invoice for that amount, so the "
                f"match is probably right; confirm with {customer} before posting."))
            return
        # Anything else: no proposal, so the payment goes back to a person.

    @staticmethod
    def _propose(tools: Toolbox, action: str, invoice_nos: list[str], explanation: str) -> None:
        tools.call("propose", {"action": action, "invoice_nos": invoice_nos, "explanation": explanation})


SYSTEM_PROMPT = """You help the accounts team of {sender} clear bank payments that Recon, a rules-based
matcher, couldn't settle on its own. Work on one payment at a time.

1. Call get_case first.
2. Before deciding, look at the customer's invoices and earlier payments. Use run_sql for anything else.
3. Then call propose exactly once, with the action a careful accountant would take:
   - confirm_match: the evidence clearly supports the invoice Recon matched.
   - record_advance: they paid more than was due; keep the extra as an advance (list the invoice that was
     overpaid, then the open invoice the advance can go against, if any).
   - adjust_or_refund: a duplicate or extra payment to adjust against an open invoice or refund.
   - ask_customer: the evidence isn't enough, so the email asks them to confirm.
   - not_customer_payment: interest, a refund or a transfer, and no customer is named.
4. Never invent amounts, dates or invoice numbers. Use only what the tools return. You only propose; a person
   approves every decision about money.
5. explanation: two or three plain sentences for the accountant, citing the evidence you found.
   email_body is optional. If you write one, keep it polite, under 120 words, in Indian business English,
   starting with "Subject:". If you leave it out, a standard email is used.

{schema}"""


class GeminiPlanner:
    """An LLM chooses the tools and the action. The tools still enforce every guardrail."""

    name = "Gemini"

    def __init__(self, api_key: str = "", model: str = "gemini-2.5-flash", client=None):
        if client is None:
            from google import genai  # imported here so Recon runs without the package
            client = genai.Client(api_key=api_key)
        self.client = client
        self.model = model

    def run(self, case: dict, tools: Toolbox, max_steps: int = 8) -> None:
        from google.genai import types

        config = types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT.format(sender=tools.sender, schema=SCHEMA_NOTE),
            tools=[types.Tool(function_declarations=[
                types.FunctionDeclaration(name=s["name"], description=s["description"],
                                          parameters_json_schema=s["parameters"]) for s in TOOL_SPECS])],
            tool_config=types.ToolConfig(function_calling_config=types.FunctionCallingConfig(mode="ANY")),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            temperature=0,
        )
        contents = [types.Content(role="user", parts=[types.Part.from_text(
            text=f"Payment {case['payment_id']} needs a decision. Recon said: {case['recon_says']}")])]
        for _ in range(max_steps):
            response = self.client.models.generate_content(model=self.model, contents=contents, config=config)
            calls = response.function_calls or []
            if not calls:
                return
            contents.append(response.candidates[0].content)
            replies = []
            for call in calls:
                result = tools.call(call.name, dict(call.args or {}))
                replies.append(types.Part.from_function_response(name=call.name, response={"result": result}))
                if tools.proposal is not None:
                    return
            contents.append(types.Content(role="user", parts=replies))


# ---------------------------------------------------------------------------
# Running the agent
# ---------------------------------------------------------------------------

def run_agent(result: ReconResult, sender: str = "", planner=None, max_steps: int = 8) -> list[Proposal]:
    """Propose an action for every payment that needs a person. Nothing is applied."""
    rules = RulePlanner()
    planner = planner or rules
    tools = Toolbox(result, sender)
    proposals = []
    failure = None  # once the AI fails, don't keep calling it for every payment
    try:
        for case in tools.cases.values():
            proposal, error = _decide(case, tools, rules if failure else planner, rules, max_steps)
            if failure:
                proposal.warnings.insert(0, f"The AI planner was unavailable ({failure}), so the built-in rules "
                                            "handled this one.")
            failure = failure or error
            proposals.append(proposal)
    finally:
        tools.close()
    return proposals


def _decide(case: dict, tools: Toolbox, planner, rules: RulePlanner, max_steps: int) -> tuple[Proposal, str | None]:
    tools.start(case)
    used, error = planner, None
    try:
        planner.run(case, tools, max_steps)
    except Exception as err:  # network, quota, bad key, a reply we can't read
        if planner is rules:
            raise
        used, error = rules, type(err).__name__
        tools.start(case)
        rules.run(case, tools, max_steps)

    proposal = tools.proposal
    if proposal is None:
        proposal = Proposal(payment_id=case["payment_id"], date=case["date"], amount=case["amount"],
                            customer=case["customer"], action=ESCALATED, invoice_nos=[],
                            explanation=("The agent couldn't settle on an action, so this one needs a person. "
                                         "Everything it looked up is in the steps below."),
                            email=None, planner=used.name)
    proposal.planner = used.name
    proposal.trace = tools.trace
    if error:
        proposal.warnings.insert(0, f"The AI planner failed ({error}), so the built-in rules handled this one.")
    return proposal, error
