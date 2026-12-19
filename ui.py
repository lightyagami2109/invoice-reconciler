"""HTML building blocks for the Recon page: the tally strip, ledger rows and the 'who owes you' list.

Visual idea: an accountant's passbook. Reconciled payments get a tick, payments to check are
pencilled in (hatched), and payments that match nothing are left as empty red boxes.
"""

from __future__ import annotations

from html import escape

import pandas as pd

from recon import HIGH
from recon.matcher import ReconResult
from recon.money import fmt_inr

CSS = """
<style>
:root {
  --rc-paper: #F4F7F2;
  --rc-ink: #1D2B33;
  --rc-ink-soft: #55656D;
  --rc-rule: #CCDACF;
  --rc-tick: #2E7A4F;
  --rc-pencil: #A86B12;
  --rc-red: #B23A3A;
  --rc-blue: #22507A;
  --rc-due: #9DB3C4;
}
.block-container { max-width: 1080px; padding-top: 4.5rem; }

/* Wordmark: the name, with the accountant's tick after it */
.rc-word { font-weight: 800; font-size: 2.6rem; line-height: 1; letter-spacing: -0.025em;
           color: var(--rc-ink); display: inline-flex; align-items: flex-end; gap: .1em; }
.rc-word::after { content: ""; width: .28em; height: .55em; margin: 0 0 .18em .12em;
                  border: solid var(--rc-tick); border-width: 0 .1em .1em 0; transform: rotate(40deg); }
.rc-sub { color: var(--rc-ink-soft); margin: .55rem 0 0; font-size: 1rem; }

/* Summary sentence + tally strip */
.rc-summary { font-size: 1.7rem; font-weight: 600; line-height: 1.3; letter-spacing: -0.01em;
              color: var(--rc-ink); max-width: 40ch; margin: .4rem 0 0; }
.rc-tally { display: flex; gap: 4px; margin: 1.2rem 0 .7rem; }
.rc-cell { flex: 1 1 0; min-width: 6px; height: 46px; border-radius: 3px; position: relative; }
.rc-cell.ok { background: var(--rc-tick); }
.rc-cell.ok::after { content: ""; position: absolute; left: 50%; top: 50%; width: 6px; height: 13px;
                     border: solid #fff; border-width: 0 2.5px 2.5px 0;
                     transform: translate(-50%, -62%) rotate(42deg); }
.rc-cell.check { background: repeating-linear-gradient(135deg, var(--rc-pencil) 0 2px, transparent 2px 7px);
                 box-shadow: inset 0 0 0 1.5px var(--rc-pencil); }
.rc-cell.miss { box-shadow: inset 0 0 0 1.5px var(--rc-red); }
.rc-tally.dense { gap: 2px; }
.rc-tally.dense .rc-cell::after { display: none; }
.rc-legend { display: flex; flex-wrap: wrap; gap: .4rem 1.8rem; color: var(--rc-ink-soft); font-size: .95rem; }
.rc-legend b { color: var(--rc-ink); font-variant-numeric: tabular-nums; }
.rc-sw { display: inline-block; width: 12px; height: 12px; border-radius: 2px; margin-right: .45rem;
         vertical-align: -1px; }
.rc-sw.ok { background: var(--rc-tick); }
.rc-sw.check { background: repeating-linear-gradient(135deg, var(--rc-pencil) 0 1.5px, transparent 1.5px 4px);
               box-shadow: inset 0 0 0 1.5px var(--rc-pencil); }
.rc-sw.miss { box-shadow: inset 0 0 0 1.5px var(--rc-red); }
.rc-owe { margin: 1.3rem 0 .2rem; font-size: 1.1rem; color: var(--rc-ink); }
.rc-owe b { font-variant-numeric: tabular-nums; }
.rc-owe .late { color: var(--rc-red); font-weight: 700; }

/* Ledger rows: date | entry | amount, ruled like a passbook */
.rc-ledger { margin-top: .3rem; }
.rc-head, .rc-row { display: grid; grid-template-columns: 4.6rem 1fr 9rem; gap: 1.1rem; }
.rc-head { color: var(--rc-ink-soft); font-size: .85rem; padding: 0 .3rem .4rem 1rem;
           border-bottom: 1.5px solid var(--rc-ink); }
.rc-head span:last-child { text-align: right; }
.rc-row { position: relative; padding: .95rem .3rem .95rem 1rem; border-bottom: 1px solid var(--rc-rule); }
.rc-row::before { content: ""; position: absolute; left: 0; top: 1rem; bottom: 1rem; width: 3px;
                  border-radius: 2px; background: var(--c); }
.rc-row.check { --c: var(--rc-pencil); }
.rc-row.miss { --c: var(--rc-red); }
.rc-date { color: var(--rc-ink-soft); font-variant-numeric: tabular-nums; }
.rc-what { font-weight: 600; color: var(--rc-ink); }
.rc-why { margin-top: .25rem; color: var(--rc-ink); max-width: 68ch; line-height: 1.45; }
.rc-narr { margin-top: .4rem; color: var(--rc-ink-soft); font-size: .86rem; overflow-wrap: anywhere; }
.rc-amt { text-align: right; font-weight: 700; font-size: 1.08rem; font-variant-numeric: tabular-nums;
          color: var(--rc-ink); white-space: nowrap; }
.rc-conf { display: block; margin-top: .25rem; font-weight: 600; font-size: .8rem; color: var(--c); }

/* Who owes you */
.rc-owed { display: grid; grid-template-columns: minmax(12rem, 1.2fr) 2fr 7.5rem; gap: .5rem 1.2rem;
           align-items: center; padding: .75rem .3rem; border-bottom: 1px solid var(--rc-rule); }
.rc-owed .who { font-weight: 600; color: var(--rc-ink); }
.rc-owed .who small { display: block; font-weight: 400; color: var(--rc-ink-soft); font-size: .85rem;
                      margin-top: .1rem; }
.rc-bar { display: flex; height: 12px; border-radius: 2px; overflow: hidden; background: transparent; }
.rc-bar .late { background: var(--rc-red); }
.rc-bar .due { background: var(--rc-due); }
.rc-owed .amt { text-align: right; font-weight: 700; font-variant-numeric: tabular-nums; }
.rc-key { color: var(--rc-ink-soft); font-size: .88rem; margin: .2rem 0 .4rem; }
.rc-key .rc-sw.late { background: var(--rc-red); }
.rc-key .rc-sw.due { background: var(--rc-due); }

/* Needs you: the payments the agent worked on, one passbook entry each.
   The small strip fills with ticks as suggestions get approved. */
.rc-qhead { font-size: 1.15rem; color: var(--rc-ink); margin: .3rem 0 0; }
.rc-qhead b { font-variant-numeric: tabular-nums; }
.rc-tally.rc-queue { max-width: 26rem; margin: .7rem 0 .2rem; }
.rc-tally.rc-queue .rc-cell { height: 30px; }
.rc-tally.rc-queue .rc-cell.ok::after { width: 5px; height: 10px; border-width: 0 2px 2px 0; }
.rc-cell.rejected { background: var(--rc-rule); }

[class*="st-key-rc-card-"] { position: relative; padding: 1.1rem .3rem 1.1rem 1.2rem;
                             border-bottom: 1px solid var(--rc-rule); gap: .6rem; }
[class*="st-key-rc-card-"]::before { content: ""; position: absolute; left: 0; top: 1.2rem; bottom: 1.2rem;
                                     width: 3px; border-radius: 2px; background: var(--c); }
[class*="st-key-rc-card-check"] { --c: var(--rc-pencil); }
[class*="st-key-rc-card-miss"] { --c: var(--rc-red); }
[class*="st-key-rc-card-done"] { --c: var(--rc-tick); }
[class*="st-key-rc-card-rejected"] { --c: var(--rc-ink-soft); }
.rc-entry { display: grid; grid-template-columns: 1fr 9.5rem; gap: 1.2rem; }
.rc-entry .rc-who { color: var(--rc-ink-soft); font-size: .9rem; margin-bottom: .2rem; }
.rc-entry .rc-amt small { display: block; margin-top: .2rem; font-weight: 400; font-size: .85rem;
                          color: var(--rc-ink-soft); }

@media (max-width: 700px) {
  .rc-summary { font-size: 1.35rem; }
  .rc-head { display: none; }
  .rc-row { grid-template-columns: 1fr auto; }
  .rc-date { grid-column: 1 / -1; }
  .rc-owed { grid-template-columns: 1fr auto; }
  .rc-bar { grid-column: 1 / -1; grid-row: 2; }
  .rc-entry { grid-template-columns: 1fr; }
  .rc-entry .rc-amt { text-align: left; }
}
</style>
"""


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def header(company: str, result: ReconResult, payments: pd.DataFrame, invoice_count: int) -> str:
    start, end = payments["date"].min(), payments["date"].max()
    period = f"{start:%d %b} to {end:%d %b %Y}" if start != end else f"on {end:%d %b %Y}"
    return (f'<div class="rc-word">Recon</div>'
            f'<p class="rc-sub">{escape(company)}: payments received {period}, '
            f'checked against {_plural(invoice_count, "invoice", "invoices")}.</p>')


def summary(result: ReconResult) -> str:
    """Plain-English sentence, the tally strip, its key, and what customers still owe."""
    s = result.summary
    n, ok, check, miss = s["payments"], s["auto_matched"], s["needs_review"], s["unmatched"]

    if ok == n:
        sentence = f"All {_plural(n, 'payment', 'payments')} are reconciled."
    else:
        parts = []
        if ok:
            parts.append(f"{ok} {'is' if ok == 1 else 'are'} reconciled")
        if check:
            parts.append(f"{check} need{'s' if check == 1 else ''} a check")
        if miss:
            parts.append(f"{miss} {'doesn’t' if miss == 1 else 'don’t'} match any invoice")
        tail = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
        sentence = f"{_plural(n, 'payment', 'payments')} came in. {tail[0].upper() + tail[1:]}."

    cells = []
    ordered = [(r, "ok") for r in result.auto_matched.itertuples()] + \
              [(r, "check") for r in result.needs_review.itertuples()] + \
              [(r, "miss") for r in result.unmatched_payments.itertuples()]
    for row, kind in ordered:
        who = getattr(row, "invoice_nos", "") or "no invoice"
        tip = f"{row.date:%d %b}: {fmt_inr(row.amount)}, {who}"
        cells.append(f'<div class="rc-cell {kind}" title="{escape(tip)}"></div>')
    dense = " dense" if n > 80 else ""

    legend = (
        f'<span><span class="rc-sw ok"></span>Reconciled <b>{fmt_inr(s["auto_matched_total"])}</b></span>'
        f'<span><span class="rc-sw check"></span>To check <b>{fmt_inr(s["needs_review_total"])}</b></span>'
        f'<span><span class="rc-sw miss"></span>Didn’t match <b>{fmt_inr(s["unmatched_total"])}</b></span>'
    )

    if s["outstanding"] <= 0:
        owe = "Every invoice is paid."
    elif s["overdue"] > 0:
        owe = (f'Customers still owe <b>{fmt_inr(s["outstanding"])}</b>, and '
               f'<span class="late">{fmt_inr(s["overdue"])}</span> of that is overdue '
               f'across {_plural(s["overdue_invoices"], "invoice", "invoices")}.')
    else:
        owe = f'Customers still owe <b>{fmt_inr(s["outstanding"])}</b>. None of it is overdue yet.'

    return (f'<p class="rc-summary">{escape(sentence)}</p>'
            f'<div class="rc-tally{dense}" role="img" aria-label="{escape(sentence)}">{"".join(cells)}</div>'
            f'<div class="rc-legend">{legend}</div>'
            f'<p class="rc-owe">{owe}</p>')


_LEDGER_HEAD = '<div class="rc-head"><span>Date</span><span>Entry</span><span>Amount</span></div>'


def check_rows(review: pd.DataFrame) -> str:
    rows = []
    for r in review.itertuples():
        if r.applied == 0 and r.excess:
            what = f"Mentions {escape(r.invoice_nos)}, {escape(r.customer)}"
        else:
            what = f"Matched to {escape(r.invoice_nos)}, {escape(r.customer)}"
        rows.append(
            f'<div class="rc-row check"><div class="rc-date">{r.date:%d %b}</div>'
            f'<div><div class="rc-what">{what}</div><div class="rc-why">{escape(r.why)}</div>'
            f'<div class="rc-narr">Bank narration: {escape(r.description)}</div></div>'
            f'<div class="rc-amt">{fmt_inr(r.amount)}<span class="rc-conf">{escape(r.confidence)} confidence</span>'
            f'</div></div>')
    return f'<div class="rc-ledger">{_LEDGER_HEAD}{"".join(rows)}</div>'


def miss_rows(unmatched: pd.DataFrame) -> str:
    rows = []
    for r in unmatched.itertuples():
        rows.append(
            f'<div class="rc-row miss"><div class="rc-date">{r.date:%d %b}</div>'
            f'<div><div class="rc-what">Not matched to any invoice</div><div class="rc-why">{escape(r.hint)}</div>'
            f'<div class="rc-narr">Bank narration: {escape(r.description)}</div></div>'
            f'<div class="rc-amt">{fmt_inr(r.amount)}</div></div>')
    return f'<div class="rc-ledger">{_LEDGER_HEAD}{"".join(rows)}</div>'


def owed_by_customer(result: ReconResult) -> str:
    """One row per customer: how much they owe, split into overdue (red) and not yet due."""
    open_inv = result.open_invoices
    if open_inv.empty:
        return ""
    groups = []
    for customer, g in open_inv.groupby("customer"):
        late = g.loc[g["days_overdue"] > 0, "balance"].sum()
        groups.append((customer, g, float(late), float(g["balance"].sum())))
    groups.sort(key=lambda x: (-x[2], -x[3]))
    biggest = max(total for *_, total in groups)

    rows = []
    for customer, g, late, total in groups:
        oldest = int(g["days_overdue"].max())
        detail = _plural(len(g), "invoice", "invoices")
        detail += f", oldest {oldest} days overdue" if oldest > 0 else ", not due yet"
        late_w, due_w = 100 * late / biggest, 100 * (total - late) / biggest
        rows.append(
            f'<div class="rc-owed"><div class="who">{escape(customer)}<small>{detail}</small></div>'
            f'<div class="rc-bar" aria-hidden="true"><span class="late" style="width:{late_w:.2f}%"></span>'
            f'<span class="due" style="width:{due_w:.2f}%"></span></div>'
            f'<div class="amt">{fmt_inr(total)}</div></div>')
    key = ('<p class="rc-key"><span class="rc-sw late"></span>Overdue &nbsp;&nbsp; '
           '<span class="rc-sw due"></span>Not due yet</p>')
    return key + "".join(rows)


DONE, REJECTED = {"approved", "handled"}, "rejected"
_DECIDED = {"approved": "Approved", "handled": "Handled by a person", "rejected": "Rejected"}


def queue_head(proposals: list, decisions: dict, kinds: dict) -> str:
    """'2 of 7 cleared' and a strip of boxes that turn into ticks as suggestions are approved."""
    done = sum(decisions.get(p.payment_id) in DONE for p in proposals)
    waiting = sum(p.payment_id not in decisions for p in proposals)
    cells = []
    for p in proposals:
        state = decisions.get(p.payment_id)
        kind = "ok" if state in DONE else "rejected" if state == REJECTED else kinds[p.payment_id]
        tip = f"{pd.Timestamp(p.date):%d %b}: {fmt_inr(p.amount)}, {_DECIDED.get(state, 'waiting')}"
        cells.append(f'<div class="rc-cell {kind}" title="{escape(tip)}"></div>')
    if waiting:
        line = (f"<b>{done} of {len(proposals)}</b> cleared. "
                f"{_plural(waiting, 'payment is', 'payments are')} waiting for you.")
    else:
        line = f"All clear: every one of the {len(proposals)} payments has a decision."
    return f'<p class="rc-qhead">{line}</p><div class="rc-tally rc-queue">{"".join(cells)}</div>'


def proposal_entry(p, kind: str, decision: str | None) -> str:
    """The passbook entry at the top of each suggestion: who, what the agent suggests and why, amount."""
    who = escape(p.customer) if p.customer else "No customer named"
    invoices = f" ({escape(', '.join(p.invoice_nos))})" if p.invoice_nos else ""
    verb = _DECIDED.get(decision, "Suggests")
    tag = _DECIDED.get(decision) or ("Didn’t match" if kind == "miss" else "To check")
    return (f'<div class="rc-entry"><div><div class="rc-who">{who}</div>'
            f'<div class="rc-what">{verb}: {escape(p.label)}{invoices}</div>'
            f'<div class="rc-why">{escape(p.explanation)}</div></div>'
            f'<div class="rc-amt">{fmt_inr(p.amount)}<small>{pd.Timestamp(p.date):%d %b %Y}</small>'
            f'<span class="rc-conf">{tag}</span></div></div>')


__all__ = ["CSS", "header", "summary", "check_rows", "miss_rows", "owed_by_customer", "queue_head",
           "proposal_entry", "HIGH"]
