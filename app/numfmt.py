"""Indian number formatting: 12,34,567.89 (lakh / crore grouping) and ₹ amounts.

One place for every screen, PDF, CSV message and notification so an amount reads the
same everywhere (Indian English convention: the last three digits, then pairs).
"""

from __future__ import annotations

from typing import Any


def _as_float(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def group(value: Any, decimals: int = 0) -> str:
    """``1234567.5`` → ``12,34,567.50`` (with ``decimals=2``). Negative numbers keep the sign."""
    amount = _as_float(value)
    sign = "-" if amount < 0 else ""
    text = f"{abs(amount):.{decimals}f}"
    whole, _, fraction = text.partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        pairs = []
        while len(head) > 2:
            pairs.insert(0, head[-2:])
            head = head[:-2]
        if head:
            pairs.insert(0, head)
        whole = ",".join(pairs + [tail])
    return f"{sign}{whole}.{fraction}" if fraction else f"{sign}{whole}"


def inr(value: Any, symbol: str = "₹", *, paise: str = "auto") -> str:
    """An amount in rupees.

    ``paise="auto"`` drops ``.00`` for whole rupees (``₹50,000``, ``₹1,234.50``);
    ``paise="always"`` always shows two decimals (``₹50,000.00``).
    """
    amount = _as_float(value)
    sign = "-" if amount < 0 else ""
    amount = abs(amount)
    whole_rupees = round(amount, 2) == round(amount)
    decimals = 0 if (paise == "auto" and whole_rupees) else 2
    return f"{sign}{symbol}{group(amount, decimals)}"


def number(value: Any, decimals: int = 0) -> str:
    """A count or quantity: ``1,25,000``; fractions keep up to two places (``2.5``)."""
    amount = _as_float(value)
    if decimals:
        return group(amount, decimals)
    if amount % 1:
        return group(amount, 2).rstrip("0").rstrip(".")
    return group(amount, 0)


_ONES = ("", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten",
         "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen", "Seventeen",
         "Eighteen", "Nineteen")
_TENS = ("", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety")


def _below_hundred(n: int) -> str:
    if n < 20:
        return _ONES[n]
    return (_TENS[n // 10] + (" " + _ONES[n % 10] if n % 10 else "")).strip()


def _below_thousand(n: int) -> str:
    hundreds, rest = divmod(n, 100)
    parts = []
    if hundreds:
        parts.append(f"{_ONES[hundreds]} Hundred")
    if rest:
        parts.append(_below_hundred(rest))
    return " ".join(parts)


def _integer_words(n: int) -> str:
    if n == 0:
        return "Zero"
    parts = []
    crore, n = divmod(n, 10_000_000)
    lakh, n = divmod(n, 100_000)
    thousand, n = divmod(n, 1000)
    if crore:
        parts.append(f"{_integer_words(crore)} Crore")
    if lakh:
        parts.append(f"{_below_hundred(lakh)} Lakh")
    if thousand:
        parts.append(f"{_below_hundred(thousand)} Thousand")
    if n:
        parts.append(_below_thousand(n))
    return " ".join(parts)


def in_words(value: Any) -> str:
    """Amount in Indian English words: ``123456.5`` → ``Rupees One Lakh Twenty Three Thousand
    Four Hundred Fifty Six and Fifty Paise only``."""
    amount = round(abs(_as_float(value)), 2)
    rupees = int(amount)
    paise = int(round((amount - rupees) * 100))
    text = f"Rupees {_integer_words(rupees)}"
    if paise:
        text += f" and {_below_hundred(paise)} Paise"
    return text + " only"
