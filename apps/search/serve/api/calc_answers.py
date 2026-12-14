"""Everyday sums asked in words: a tip, a bill split, a sales tax, a loan's monthly payment, dice, a coin, a random number,
feet and inches in centimetres.

    answer(q) -> {"answer", "title", "detail", "question"} or None

Computed here, from the search alone: no data, nothing fetched. A search is answered only when all of it fits a form, so "64 oz
bottle" or "roll of tape" stay searches. A loan's answer says what it assumes. A coin, dice or number is drawn afresh for each
search (the operating system's random source) and nothing keeps it.
"""
from __future__ import annotations

import re
import secrets
from decimal import ROUND_HALF_UP, Decimal

_N = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+"
_MONEY = rf"\$?\s?(?P<a>{_N})\s?(?P<k>k|thousand|m|million)?(?: dollars?)?"
_PCT = rf"(?P<p>{_N})\s?(?:%|percent)"
_ASK = re.compile(r"^(?:what is|what's|whats|calculate|how much is|how much)\s+(?:a |the )?")

_TIP = [re.compile(p) for p in (rf"^{_PCT} (?:tip|gratuity) (?:on|for|of) (?:a )?{_MONEY}(?: bill| check| tab)?$",
                                rf"^(?:tip|gratuity) (?:of )?{_PCT} (?:on|for|of) (?:a )?{_MONEY}(?: bill| check| tab)?$",
                                rf"^(?:tip|gratuity) (?:on|for) (?:a )?{_MONEY}(?: bill| check| tab)?(?: at {_PCT})?$")]
_TAX = [re.compile(p) for p in (rf"^(?:sales )?tax (?:on|for) {_MONEY} at {_PCT}$", rf"^{_PCT} (?:sales )?tax (?:on|for) {_MONEY}$",
                                rf"^{_MONEY} (?:plus|with|\+) {_PCT} (?:sales )?tax$")]
_SPLIT = re.compile(rf"^split (?:a |the )?(?:bill of )?{_MONEY}(?: bill| check)? (?:by|between|among|with|into|\w+ ways? by) (?P<n>\d{{1,3}})(?: people| ways| friends)?$")
_LOAN_WORD = r"(?:(?P<kind>mortgage|home loan|car loan|auto loan|personal loan|student loan|loan)(?: payments?| calculator)?)"
_LOAN_AMOUNT = re.compile(rf"\$?(?P<a>{_N})\s?(?P<k>k|thousand|m|million)?\b(?!\s?(?:%|percent|years?|yrs?|months?|-?year))")
_LOAN_RATE = re.compile(rf"(?P<p>{_N})\s?(?:%|percent)")
_LOAN_TERM = re.compile(r"(?P<t>\d{1,3})[\s-]?(?P<u>years?|yrs?|months?|mos?)\b")
_LOAN_REST = re.compile(r"^(?:\s|,|at|for|on|a|an|of|over|with|the|apr|interest|rate|fixed|monthly|payment|payments|calculator|term|is|what|how|much|calculate|dollars?)*$")
MORTGAGE_YEARS = 30

_COIN = re.compile(r"^(?:flip|toss) (?:a |me a )?coin$|^coin (?:flip|toss)$|^heads or tails$")
_DICE = re.compile(r"^(?:roll|throw) (?:(?:a |the )?(?:(?P<n>\d{1,3})?\s?d\s?(?P<s>\d{1,4})(?:\s?(?P<sg>[+-])\s?(?P<b>\d{1,4}))?)|(?P<w>a die|a dice|dice|die|two dice|2 dice))$|^dice roll$")
_RAND = re.compile(r"^(?:pick |give me |generate )?(?:a )?(?:random )(?:number|integer)(?: generator)?(?: (?:from |between )?(?P<lo>\d{1,12}) ?(?:-|to|and|through) ?(?P<hi>\d{1,12}))?$"
                   r"|^pick a number (?:from |between )(?P<lo2>\d{1,12}) ?(?:-|to|and) ?(?P<hi2>\d{1,12})$")
_FEET = re.compile(r"^(?:convert |what is |how tall is )?(?P<f>\d)\s?(?:'|ft|feet|foot)\s?(?P<i>\d{1,2}(?:\.\d+)?)?\s?(?:\"|''|in|inch|inches)?\s+(?:in|to)\s+(?P<u>cm|centimeters?|centimetres?|m|meters?|metres?)$")


def _num(s: str, k: str | None = None) -> float:
    return float(s.replace(",", "")) * {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6}.get(k or "", 1)


def _usd(v: float) -> str:
    return f"${Decimal(repr(round(v, 8))).quantize(Decimal('0.01'), ROUND_HALF_UP):,}"


def _plain(v: float) -> str:
    return f"{v:,.4f}".rstrip("0").rstrip(".")


def tip(t: str) -> dict | None:
    for rx in _TIP:
        m = rx.match(t)
        if not m:
            continue
        bill = _num(m["a"], m["k"])
        if not 0 < bill <= 1e6:
            return None
        if not m["p"]:                              # no rate asked: the usual three
            return {"answer": " · ".join(f"{p}%: {_usd(bill * p / 100)}" for p in (15, 18, 20)), "title": f"Tip on {_usd(bill)}",
                    "detail": "total " + ", ".join(_usd(bill * (1 + p / 100)) for p in (15, 18, 20)), "question": "calc"}
        p = _num(m["p"])
        return {"answer": _usd(bill * p / 100), "title": f"{_plain(p)}% tip on {_usd(bill)}", "detail": f"total {_usd(bill * (1 + p / 100))}",
                "question": "calc"} if 0 < p <= 100 else None
    return None


def tax(t: str) -> dict | None:
    for rx in _TAX:
        m = rx.match(t)
        if m:
            a, p = _num(m["a"], m["k"]), _num(m["p"])
            return {"answer": _usd(a * (1 + p / 100)), "title": f"{_usd(a)} with {_plain(p)}% tax", "detail": f"tax {_usd(a * p / 100)}",
                    "question": "calc"} if 0 < a <= 1e9 and 0 < p <= 50 else None
    return None


def split(t: str) -> dict | None:
    m = _SPLIT.match(t)
    if not m or not 2 <= int(m["n"]) <= 100:
        return None
    a, n = _num(m["a"], m["k"]), int(m["n"])
    return {"answer": f"{_usd(a / n)} each", "title": f"{_usd(a)} split {n} ways", "detail": f"with a 20% tip, {_usd(a * 1.2 / n)} each", "question": "calc"}


def loan(t: str) -> dict | None:
    """A fixed-rate loan's monthly payment. It needs an amount, a rate and the word; a mortgage with no term is taken as 30 years, and says so."""
    w = re.search(rf"\b{_LOAN_WORD}\b", t)
    r, y = _LOAN_RATE.search(t), _LOAN_TERM.search(t)
    if not w or not r:
        return None
    rest = t
    for m in sorted((x for x in (w, r, y) if x), key=lambda x: -x.start()):
        rest = rest[:m.start()] + " " + rest[m.end():]
    a = _LOAN_AMOUNT.search(rest)
    if not a or not _LOAN_REST.match(rest[:a.start()] + " " + rest[a.end():]):
        return None
    amount, rate = _num(a["a"], a["k"]), _num(r["p"])
    home = w["kind"] in ("mortgage", "home loan")
    if not y and not home:
        return None
    months = (int(y["t"]) * (1 if y["u"].startswith("mo") else 12)) if y else MORTGAGE_YEARS * 12
    if not 100 <= amount <= 1e9 or not 0 < rate <= 40 or not 1 <= months <= 600:
        return None
    i = rate / 1200
    pay = amount * i / (1 - (1 + i) ** -months)
    term = f"{months // 12} years" if months % 12 == 0 and months > 12 else f"{months} months"
    return {"answer": f"{_usd(pay)} a month", "title": f"${amount:,.0f} {w['kind']} at {_plain(rate)}%, {term}" + ("" if y else " (assumed)"),
            "detail": f"total interest ${pay * months - amount:,.0f} · fixed rate, principal and interest only" + (", no property tax or insurance" if home else ""),
            "question": "calc"}


def chance(t: str) -> dict | None:
    if _COIN.match(t):
        return {"answer": secrets.choice(("Heads", "Tails")), "title": "Coin flip", "detail": "search again for another", "question": "chance"}
    m = _DICE.match(t)
    if m:
        n, s = int(m["n"] or 1), int(m["s"] or 6)
        if m["w"] in ("dice", "two dice", "2 dice") or t == "dice roll":
            n = 2
        b = int(m["b"] or 0) * (-1 if m["sg"] == "-" else 1)
        if not 1 <= n <= 100 or not 2 <= s <= 1000:
            return None
        rolls = [secrets.randbelow(s) + 1 for _ in range(n)]
        sides = f"{n}d{s}" + (f"{b:+d}" if b else "")
        return {"answer": str(sum(rolls) + b), "title": f"Rolled {sides}", "question": "chance",
                "detail": (" + ".join(map(str, rolls)) + " · " if 1 < n <= 20 else "") + "search again for another"}
    m = _RAND.match(t)
    if m:
        lo, hi = int(m["lo"] or m["lo2"] or 1), int(m["hi"] or m["hi2"] or 100)
        if lo >= hi:
            return None
        return {"answer": f"{lo + secrets.randbelow(hi - lo + 1):,}", "title": f"Random number from {lo:,} to {hi:,}", "detail": "search again for another", "question": "chance"}
    return None


def feet(t: str) -> dict | None:
    m = _FEET.match(t)
    if not m or (not m["i"] and "'" not in t and "f" not in t) or float(m["i"] or 0) >= 12:
        return None
    cm = (int(m["f"]) * 12 + float(m["i"] or 0)) * 2.54
    title = f"{m['f']} ft" + (f" {_plain(float(m['i']))} in" if m["i"] else "")
    return {"answer": f"{_plain(round(cm, 2))} cm" if m["u"].startswith("c") else f"{_plain(round(cm / 100, 4))} m", "title": title, "detail": "", "question": "units"}


def answer(q: str) -> dict | None:
    if not q or len(q) > 90:
        return None
    t = " ".join(q.lower().replace("’", "'").replace("”", '"').strip().rstrip("?!. ").split())
    f = feet(t)
    if f:
        return f
    t = _ASK.sub("", t)
    return tip(t) or tax(t) or split(t) or loan(t) or chance(t)
