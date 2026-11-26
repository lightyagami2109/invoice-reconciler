"""Indian-style money formatting: 2236000 -> ₹22,36,000."""

from __future__ import annotations

import re


def fmt_inr(value: float | None) -> str:
    if value is None:
        return "—"
    negative = value < 0
    value = abs(round(float(value), 2))
    decimals = 0 if value == int(value) else 2
    whole, _, frac = f"{value:.{decimals}f}".partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        # Lakh/crore grouping: pairs of digits before the last three.
        head = re.sub(r"(\d)(?=(\d{2})+$)", r"\1,", head)
        whole = f"{head},{tail}"
    text = f"₹{whole}" + (f".{frac}" if decimals else "")
    return f"-{text}" if negative else text


def fmt_pct(rate: float) -> str:
    pct = rate * 100
    return f"{pct:g}%"
