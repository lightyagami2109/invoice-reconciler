"""Match incoming bank payments to open invoices.

The engine works in passes, from most certain to least certain:

  1. Invoice number in the narration   ("NEFT ... INV-1042")
  2. Customer name + exact amount       (or amount minus TDS)
  3. Customer name + several invoices   (one payment settling 2-3 bills)
  4. Amount + date only                 (no name, no reference: flagged for review)

Each pass only sees payments the earlier passes couldn't place, so a strong
signal always beats a weak one. Every match records *why* it was made and how
confident we are, because finance teams won't trust a black box.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from itertools import combinations

import pandas as pd
from rapidfuzz import fuzz

from .money import fmt_inr, fmt_pct

HIGH, MEDIUM, LOW = "High", "Medium", "Low"

# Words that don't help identify a company ("Pvt Ltd", "LLP", "M/s" ...).
_COMPANY_WORDS = {"PVT", "PRIVATE", "LTD", "LIMITED", "LLP", "LLC", "INC", "CO", "COMPANY",
                  "THE", "MS", "CORP", "CORPORATION"}
_SEPARATORS = r"[\s\-/#:._]*"


@dataclass
class Settings:
    amount_tolerance: float = 1.0       # ₹ difference still treated as equal (rounding)
    days_before_invoice: int = 7        # a payment may arrive a little before the invoice (advance)
    days_after_due: int = 60            # ...or up to this many days after the due date
    name_threshold: int = 85            # 0-100: how closely the narration must match a customer name
    tds_rates: tuple[float, ...] = (0.01, 0.02, 0.10)
    max_invoices_per_payment: int = 3
    as_of: pd.Timestamp | None = None   # date to age invoices against; default = last statement date


@dataclass
class ReconResult:
    matches: pd.DataFrame               # every payment we placed, with confidence and reason
    unmatched_payments: pd.DataFrame    # payments we couldn't place, with a hint
    invoices: pd.DataFrame              # every invoice with received / TDS / balance / status
    as_of: pd.Timestamp
    summary: dict = field(default_factory=dict)

    @property
    def auto_matched(self) -> pd.DataFrame:
        return self.matches[self.matches["confidence"] == HIGH]

    @property
    def needs_review(self) -> pd.DataFrame:
        return self.matches[self.matches["confidence"] != HIGH]

    @property
    def open_invoices(self) -> pd.DataFrame:
        return self.invoices[self.invoices["status"] != "Paid"]


# ---------------------------------------------------------------------------
# Building blocks
# ---------------------------------------------------------------------------

def clean_name(text: str) -> str:
    """'M/s Mehta & Sons Pvt. Ltd.' -> 'MEHTA AND SONS'."""
    text = str(text).upper().replace("&", " AND ")
    words = re.sub(r"[^A-Z0-9]+", " ", text).split()
    return " ".join(w for w in words if w not in _COMPANY_WORDS and len(w) > 1)


def name_score(customer_clean: str, text_clean: str) -> float:
    """0-100: how strongly a bank narration names this customer.

    partial_ratio finds the best-matching stretch of the narration, so it
    copes with the bank truncating names ('KAVERI TEXTILES PRIVATE LI').
    """
    if not customer_clean or not text_clean:
        return 0.0
    if len(customer_clean) < 6:  # very short names: insist on the whole word
        return 100.0 if re.search(rf"\b{re.escape(customer_clean)}\b", text_clean) else 0.0
    return float(fuzz.partial_ratio(customer_clean, text_clean))


def invoice_pattern(invoice_no: str) -> re.Pattern:
    """Regex that finds an invoice number however the customer typed it.

    'INV-1042' matches 'INV-1042', 'inv1042', 'INV 1042', 'INV/01042'
    but not 'INV-10421' or 'XINV-1042'.
    """
    chunks = re.findall(r"[A-Za-z]+|\d+", str(invoice_no))
    if not chunks:
        return re.compile(r"(?!x)x")  # matches nothing
    parts = ["0*" + c.lstrip("0") if c.isdigit() and c.lstrip("0") else re.escape(c) for c in chunks]
    tail = r"(?![0-9])" if chunks[-1].isdigit() else r"(?![A-Za-z])"
    return re.compile(rf"(?<![A-Za-z0-9]){_SEPARATORS.join(parts)}{tail}", re.IGNORECASE)


def _join(values) -> str:
    return ", ".join(str(v) for v in values)


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------

class _Matcher:
    def __init__(self, payments: pd.DataFrame, invoices: pd.DataFrame, settings: Settings):
        self.s = settings
        self.tol = settings.amount_tolerance

        inv = invoices.copy().sort_values(["invoice_date", "invoice_no"], kind="stable").reset_index(drop=True)
        if "taxable_value" not in inv:
            inv["taxable_value"] = float("nan")
        inv["amount"] = inv["amount"].astype(float)
        inv["received"] = 0.0
        inv["tds"] = 0.0
        inv["balance"] = inv["amount"]
        self.inv = inv
        self.patterns = [invoice_pattern(n) for n in inv["invoice_no"]]
        self.inv_names = [clean_name(c) for c in inv["customer"]]

        pays = payments.copy().sort_values("date", kind="stable").reset_index(drop=True)
        if "reference" not in pays:
            pays["reference"] = ""
        self.pays = pays
        self.texts = (pays["description"].fillna("").astype(str) + " "
                      + pays["reference"].fillna("").astype(str)).str.upper().tolist()
        self.clean_texts = [clean_name(t) for t in self.texts]

        self.rows: list[dict] = []
        self.done: set[str] = set()
        self.current_pass = 0  # which of the four passes is running, saved with each match

    # --- helpers ----------------------------------------------------------

    def _is_open(self, j: int) -> bool:
        return self.inv.at[j, "balance"] > self.tol

    def _in_window(self, pay_date: pd.Timestamp, j: int) -> bool:
        start, due = self.inv.at[j, "invoice_date"], self.inv.at[j, "due_date"]
        end = due if pd.notna(due) else start
        if pd.notna(start) and pay_date < start - pd.Timedelta(days=self.s.days_before_invoice):
            return False
        if pd.notna(end) and pay_date > end + pd.Timedelta(days=self.s.days_after_due):
            return False
        return True

    def _named_customers(self, i: int) -> dict[str, float]:
        """Customers (cleaned names) this payment's narration mentions, with scores."""
        scores = {}
        for name in set(self.inv_names):
            score = name_score(name, self.clean_texts[i])
            if score >= self.s.name_threshold:
                scores[name] = score
        return scores

    def _tds_fit(self, paid: float, j: int) -> tuple[float, float] | None:
        """If `paid` = invoice total minus TDS at a standard rate, return (rate, tds).

        TDS is charged on the value before GST, so we use the taxable value when the
        invoice list has it, and the total otherwise.
        """
        row = self.inv.loc[j]
        if row["received"] > 0 or row["tds"] > 0:
            return None  # only untouched invoices
        base = row["taxable_value"] if pd.notna(row["taxable_value"]) else row["amount"]
        for rate in self.s.tds_rates:
            tds = round(rate * base, 2)
            if abs(row["balance"] - tds - paid) <= self.tol:
                return rate, row["balance"] - paid
        return None

    def _allocate(self, invoice_ids: list[int], amount: float) -> dict[int, float]:
        """Spread a payment over invoices, oldest first."""
        cash, left = {}, amount
        for j in invoice_ids:
            take = min(self.inv.at[j, "balance"], left)
            if take > 0:
                cash[j] = take
                left -= take
        return cash

    def _match(self, invoices, confidence, rule, why, cash=None, tds=None, excess=0.0) -> dict:
        return {"invoices": list(invoices), "cash": cash or {}, "tds": tds or {}, "excess": excess,
                "confidence": confidence, "rule": rule, "why": why}

    def _record(self, i: int, m: dict) -> None:
        pay = self.pays.loc[i]
        for j, amount in m["cash"].items():
            self.inv.at[j, "received"] += amount
            self.inv.at[j, "balance"] -= amount
        for j, amount in m["tds"].items():
            self.inv.at[j, "tds"] += amount
            self.inv.at[j, "balance"] -= amount
        ids = m["invoices"]
        self.rows.append({
            "payment_id": pay["payment_id"],
            "date": pay["date"],
            "description": pay["description"],
            "amount": pay["amount"],
            "invoice_nos": _join(self.inv.loc[ids, "invoice_no"]),
            "customer": _join(dict.fromkeys(self.inv.loc[ids, "customer"])),
            "applied": round(sum(m["cash"].values()), 2),
            "tds": round(sum(m["tds"].values()), 2),
            "excess": round(m["excess"], 2),
            "confidence": m["confidence"],
            "rule": m["rule"],
            "why": m["why"],
            "match_pass": self.current_pass,
        })
        self.done.add(pay["payment_id"])

    # --- pass 1: invoice number in the narration --------------------------

    def by_reference(self, i: int, paid: float) -> dict | None:
        hits = [j for j, pattern in enumerate(self.patterns) if pattern.search(self.texts[i])]
        if not hits:
            return None
        inv = self.inv
        nos = _join(inv.loc[hits, "invoice_no"])
        open_hits = [j for j in hits if self._is_open(j)]
        if not open_hits:
            return self._match(hits, LOW, "Invoice already paid",
                               f"Narration mentions {nos}, which is already fully paid. Possible duplicate "
                               "payment: confirm with the customer before refunding or adjusting.",
                               excess=paid)

        due = float(inv.loc[open_hits, "balance"].sum())
        diff = paid - due
        if abs(diff) <= self.tol:
            return self._match(open_hits, HIGH, "Invoice number in narration",
                               f"Narration mentions {nos} and {fmt_inr(paid)} matches the amount due.",
                               cash={j: inv.at[j, "balance"] for j in open_hits})
        if diff < 0:
            if len(open_hits) == 1 and (fit := self._tds_fit(paid, open_hits[0])):
                j, (rate, tds) = open_hits[0], fit
                return self._match([j], HIGH, f"Invoice number in narration · {fmt_pct(rate)} TDS",
                                   f"Narration mentions {nos}. The customer paid {fmt_inr(paid)} after deducting "
                                   f"{fmt_pct(rate)} TDS ({fmt_inr(tds)}). Book the TDS as receivable and ask for "
                                   "Form 16A.",
                                   cash={j: paid}, tds={j: tds})
            return self._match(open_hits, HIGH, "Invoice number in narration · part payment",
                               f"Narration mentions {nos}. Received {fmt_inr(paid)} of {fmt_inr(due)}; "
                               f"{fmt_inr(-diff)} is still due.",
                               cash=self._allocate(open_hits, paid))
        return self._match(open_hits, MEDIUM, "Invoice number in narration · overpaid",
                           f"Narration mentions {nos}, but {fmt_inr(paid)} is {fmt_inr(diff)} more than the "
                           f"{fmt_inr(due)} due. Check whether the extra is an advance or needs a refund.",
                           cash={j: inv.at[j, "balance"] for j in open_hits}, excess=diff)

    # --- pass 2: customer name + amount (or amount minus TDS) -------------

    def by_name_and_amount(self, i: int, paid: float) -> dict | None:
        names = self._named_customers(i)
        if not names:
            return None
        pay_date = self.pays.at[i, "date"]
        inv = self.inv
        candidates = [j for j in inv.index if self.inv_names[j] in names
                      and self._is_open(j) and self._in_window(pay_date, j)]
        best = max(names.values())

        exact = [j for j in candidates if abs(inv.at[j, "balance"] - paid) <= self.tol]
        if exact:
            j = exact[0]  # candidates are oldest-first
            no, customer = inv.at[j, "invoice_no"], inv.at[j, "customer"]
            if len(exact) == 1:
                confidence = HIGH if best >= 95 else MEDIUM
                why = f"Narration names {customer} and {fmt_inr(paid)} matches {no} exactly."
                if confidence == MEDIUM:
                    why += f" The name match is approximate ({best:.0f}/100), so give it a quick look."
            else:
                confidence = MEDIUM
                rest = _join(inv.loc[exact[1:], "invoice_no"])
                why = (f"{customer} has {len(exact)} open invoices for {fmt_inr(paid)}. Matched the oldest "
                       f"({no}); the other{'s are' if len(exact) > 2 else ' is'} {rest}. "
                       "Check which one they meant.")
            return self._match([j], confidence, "Customer name + amount", why, cash={j: inv.at[j, "balance"]})

        tds_fits = [(j, fit) for j in candidates if (fit := self._tds_fit(paid, j))]
        if tds_fits:
            j, (rate, tds) = tds_fits[0]
            confidence = HIGH if len(tds_fits) == 1 and best >= 95 else MEDIUM
            return self._match([j], confidence, f"Customer name + amount · {fmt_pct(rate)} TDS",
                               f"Narration names {inv.at[j, 'customer']}. {fmt_inr(paid)} is "
                               f"{inv.at[j, 'invoice_no']}'s {fmt_inr(inv.at[j, 'amount'])} minus {fmt_pct(rate)} "
                               f"TDS ({fmt_inr(tds)}). Book the TDS as receivable and ask for Form 16A.",
                               cash={j: paid}, tds={j: tds})
        return None

    # --- pass 3: one payment covering several invoices --------------------

    def by_name_combination(self, i: int, paid: float) -> dict | None:
        names = self._named_customers(i)
        if not names:
            return None
        pay_date = self.pays.at[i, "date"]
        inv = self.inv
        candidates = [j for j in inv.index if self.inv_names[j] in names
                      and self._is_open(j) and self._in_window(pay_date, j)][:12]
        found: list[tuple[int, ...]] = []
        for size in range(2, min(self.s.max_invoices_per_payment, len(candidates)) + 1):
            for combo in combinations(candidates, size):
                if abs(sum(inv.at[j, "balance"] for j in combo) - paid) <= self.tol:
                    found.append(combo)
                    if len(found) > 1:
                        break
            if found:
                break  # prefer the fewest invoices
        if not found:
            return None
        combo = found[0]
        parts = " + ".join(fmt_inr(inv.at[j, "balance"]) for j in combo)
        why = (f"One payment from {_join(dict.fromkeys(inv.loc[list(combo), 'customer']))} covers "
               f"{_join(inv.loc[list(combo), 'invoice_no'])} ({parts} = {fmt_inr(paid)}).")
        confidence = HIGH
        if len(found) > 1:
            confidence = MEDIUM
            why += " Another set of their invoices adds up to the same total, so confirm which ones."
        return self._match(combo, confidence, "Customer name + several invoices", why,
                           cash={j: inv.at[j, "balance"] for j in combo})

    # --- pass 4: amount and date only -------------------------------------

    def by_amount_only(self, i: int, paid: float) -> dict | None:
        pay_date = self.pays.at[i, "date"]
        inv = self.inv
        candidates = [j for j in inv.index if self._is_open(j) and self._in_window(pay_date, j)
                      and abs(inv.at[j, "balance"] - paid) <= self.tol]
        if len(candidates) != 1:
            return None
        j = candidates[0]
        return self._match([j], LOW, "Amount and date only",
                           f"{fmt_inr(paid)} matches {inv.at[j, 'invoice_no']} from {inv.at[j, 'customer']} and "
                           "the date fits, but the narration doesn't name the customer or the invoice. "
                           "Confirm before posting.",
                           cash={j: inv.at[j, "balance"]})

    # --- leftovers ---------------------------------------------------------

    def hint(self, i: int, paid: float) -> str:
        inv = self.inv
        names = self._named_customers(i)
        if names:
            owed = [j for j in inv.index if self.inv_names[j] in names and self._is_open(j)]
            who = _join(dict.fromkeys(inv.loc[[j for j in inv.index if self.inv_names[j] in names], "customer"]))
            if owed:
                total = float(inv.loc[owed, "balance"].sum())
                return (f"Names {who}, who owes {fmt_inr(total)} on {_join(inv.loc[owed, 'invoice_no'])}. "
                        "The amount doesn't fit any of them, so it may be a part-payment: ask which invoice it's for.")
            return f"Names {who}, but they have no open invoices. Could be an advance or a duplicate."
        same = [j for j in inv.index if self._is_open(j) and abs(inv.at[j, "balance"] - paid) <= self.tol]
        if len(same) > 1:
            return (f"{len(same)} open invoices are for exactly {fmt_inr(paid)} "
                    f"({_join(inv.loc[same, 'invoice_no'])}). Ask the payer which one this is.")
        return ("No invoice number, customer name or matching amount. Probably not a customer payment "
                "(interest, a refund or an internal transfer).")

    def run(self) -> ReconResult:
        passes = (self.by_reference, self.by_name_and_amount, self.by_name_combination, self.by_amount_only)
        for pass_no, step in enumerate(passes, start=1):
            self.current_pass = pass_no
            for i in self.pays.index:
                if self.pays.at[i, "payment_id"] in self.done:
                    continue
                match = step(i, float(self.pays.at[i, "amount"]))
                if match:
                    self._record(i, match)
        return self._result()

    def _result(self) -> ReconResult:
        pays, inv = self.pays, self.inv
        as_of = self.s.as_of or (pays["date"].max() if len(pays) else pd.Timestamp.today().normalize())

        match_cols = ["payment_id", "date", "description", "amount", "invoice_nos", "customer",
                      "applied", "tds", "excess", "confidence", "rule", "why", "match_pass"]
        matches = pd.DataFrame(self.rows, columns=match_cols)
        if len(matches):
            matches = matches.sort_values(["date", "payment_id"]).reset_index(drop=True)

        unmatched = pays[~pays["payment_id"].isin(self.done)].copy()
        unmatched["hint"] = [self.hint(i, float(unmatched.at[i, "amount"])) for i in unmatched.index]
        unmatched = unmatched[["payment_id", "date", "description", "reference", "amount", "hint"]]
        unmatched = unmatched.reset_index(drop=True)

        inv = inv.copy()
        inv["balance"] = inv["balance"].round(2)
        settled = inv["balance"] <= self.tol
        inv.loc[settled, "balance"] = 0.0
        touched = (inv["received"] + inv["tds"]) > 0
        inv["status"] = "Unpaid"
        inv.loc[touched, "status"] = "Part-paid"
        inv.loc[settled, "status"] = "Paid"
        overdue = (as_of - inv["due_date"]).dt.days
        inv["days_overdue"] = overdue.where(~settled & overdue.notna(), 0).clip(lower=0).astype(int)
        inv["aging"] = pd.cut(inv["days_overdue"], [-1, 0, 30, 60, 10**6],
                              labels=["Not due", "1-30 days", "31-60 days", "60+ days"]).astype(str)
        inv.loc[settled, "aging"] = ""

        high = matches["confidence"] == HIGH
        open_inv = inv[~settled]
        summary = {
            "payments": len(pays),
            "payments_total": float(pays["amount"].sum()),
            "auto_matched": int(high.sum()),
            "auto_matched_total": float(matches.loc[high, "amount"].sum()),
            "needs_review": int((~high).sum()),
            "needs_review_total": float(matches.loc[~high, "amount"].sum()),
            "unmatched": len(unmatched),
            "unmatched_total": float(unmatched["amount"].sum()),
            "auto_match_rate": float(high.sum() / len(pays)) if len(pays) else 0.0,
            "invoices": len(inv),
            "invoiced_total": float(inv["amount"].sum()),
            "outstanding": float(open_inv["balance"].sum()),
            "open_invoices": len(open_inv),
            "overdue": float(open_inv.loc[open_inv["days_overdue"] > 0, "balance"].sum()),
            "overdue_invoices": int((open_inv["days_overdue"] > 0).sum()),
            "tds_total": float(inv["tds"].sum()),
        }
        return ReconResult(matches=matches, unmatched_payments=unmatched, invoices=inv,
                           as_of=as_of, summary=summary)


def reconcile(payments: pd.DataFrame, invoices: pd.DataFrame, settings: Settings | None = None) -> ReconResult:
    """Match payments (from loaders.normalize_payments) to invoices (from normalize_invoices)."""
    return _Matcher(payments, invoices, settings or Settings()).run()
