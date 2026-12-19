"""'who won the super bowl': the newest edition's winner (search audit 2026-12-18).

A series' own article holds no winner (Super Bowl, World Series, Stanley Cup, Masters Tournament); its editions do, each
linked to the next by "followed by" (P156). One edition is found by name (this year's or one of the five before, "{year}
{name}" and the usual suffixes, or a numbered "{name} LX"), then the links are followed while the next edition has a
winner. The card is the facts layer's own, titled with the edition ("2026 World Series").

    card(F, q, lk, today) -> the winner card, or None (no winner question, or no edition found)
    latest_edition(F, name, pid, lk, today) -> the edition's doc id, or None

Its own file, not part of facts.py: the result list's stage version counts facts.py whole (stage_version.py), so a
change there would retire every stored answer. This is asked only for the answer box, when facts.py gave no card.
SEARCH_FACTS_LATEST=0 turns it off.
"""
from __future__ import annotations

import datetime as dt
import os

LATEST_ON = os.environ.get("SEARCH_FACTS_LATEST", "1") != "0"
YEARS_BACK = 6
FORMS = ("{y} {n}", "{y} {n} final", "{y} {n} finals", "{y} {n} tournament", "{y} {n} championship")
NUMBERS = (60, 50, 40, 30, 20, 10, 5, 1)


def roman(n: int) -> str:
    out = ""
    for v, r in ((100, "C"), (90, "XC"), (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")):
        while n >= v:
            out, n = out + r, n - v
    return out


def _pid(F, prop: str) -> int:
    return next((pid for pid, p in F.props.items() if p["prop"] == prop), -1)


def latest_edition(F, name: str, pid: int, lk, today: dt.date) -> int | None:
    nxt = _pid(F, "P156")
    seed = None
    for y in range(today.year, today.year - YEARS_BACK, -1):
        for form in FORMS:
            seed = F.resolve(form.format(y=y, n=name), pid, lk, bare=False)
            if seed is not None:
                break
        if seed is not None:
            break
    if seed is None:
        for n in NUMBERS:
            seed = F.resolve(f"{name} {roman(n)}", pid, lk, bare=False)
            if seed is not None:
                break
    if seed is None or nxt < 0:
        return None
    d, seen = seed, {seed}
    for _ in range(120):
        later = [v[5] for v in F.facts_of(d, nxt) if v[5] is not None and v[5] not in seen and F.has(v[5], pid)]
        if not later:
            break
        d = later[0]
        seen.add(d)
    return d


def card(F, q: str, lk, today: dt.date | None = None) -> dict | None:
    if not LATEST_ON or F is None:
        return None
    win = _pid(F, "P1346")
    if win < 0:
        return None
    today = today or dt.date.today()
    for pid, name in F.parse(q):
        if pid != win or F.resolve(name, pid, lk) is not None:      # an edition named ("super bowl lix"): facts.py answered it
            continue
        d = latest_edition(F, name, pid, lk, today)
        if d is not None:
            got = F.fact_card(d, pid, lk, today)
            if got:
                return got
    return None
