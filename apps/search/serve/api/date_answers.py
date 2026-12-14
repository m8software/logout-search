"""Dates worked out on the box: when a holiday is, how long until a day, the weekday of a date.

    answer(q, now=None) -> {"answer", "title", "detail", "question": "calendar"} or None

The same dict as instant_answers.py, which calls this. Standard library only: every date comes from a rule written
below (the fourth Thursday of November, the Gregorian Easter), so there is no data file, no licence and no request.

  "when is thanksgiving 2027"      -> Thursday, November 25, 2027
  "how many days until christmas"  -> 11 days
  "what day is july 4 2027"        -> Sunday
  "90 days from today"             -> Sunday, March 14, 2027
  "days between march 3 and june 1"-> 90 days

"Today" is the date in DATES_TZ: the engine does not know the searcher's zone, so an answer that counts from today
names the day it counted from. "What is today's date" is left alone for the same reason.

Only holidays with a fixed rule are here. Hanukkah, Ramadan, Diwali and the Lunar New Year follow other calendars (and
some a sighting of the moon), so they stay ordinary searches. A bare "<holiday> <year>" is answered only from this
year on: "halloween 2018" and "independence day 2016" are films.
"""
from __future__ import annotations

import datetime as dt
import re

DATES_TZ = "America/New_York"
YEARS = (1583, 2999)                          # the Gregorian calendar's first whole year; Easter's rule holds in it
MAX_COUNT = 100_000                           # "N days from today"

_MONTHS = ("january february march april may june july august september october november december").split()
_MONTH = {m: i for i, m in enumerate(_MONTHS, 1)} | {m[:3]: i for i, m in enumerate(_MONTHS, 1)} | {"sept": 9}


def _nth(year: int, month: int, weekday: int, n: int) -> dt.date:
    """The n-th weekday (Monday 0) of a month; n = -1 is the last."""
    if n < 0:
        last = (dt.date(year, month, 28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
        return last - dt.timedelta(days=(last.weekday() - weekday) % 7)
    first = dt.date(year, month, 1)
    return first + dt.timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def easter(year: int) -> dt.date:
    """Western Easter (the anonymous Gregorian algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    el = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * el) // 451
    month, day = divmod(h + el - 7 * m + 114, 31)
    return dt.date(year, month, day + 1)


def _fixed(month: int, day: int):
    return lambda y: dt.date(y, month, day)


def _from_easter(days: int):
    return lambda y: easter(y) + dt.timedelta(days=days)


_THANKS = lambda y: _nth(y, 11, 3, 4)
_US = "United States"
# (shown name, rule, note, the ways people write it)
_HOLIDAYS = [
    ("New Year's Day", _fixed(1, 1), "", "new years day|new year|new years"),
    ("Martin Luther King Jr. Day", lambda y: _nth(y, 1, 0, 3), _US, "martin luther king jr day|martin luther king day|mlk day"),
    ("Groundhog Day", _fixed(2, 2), "", "groundhog day"),
    ("Valentine's Day", _fixed(2, 14), "", "valentines day|valentines"),
    ("Presidents' Day", lambda y: _nth(y, 2, 0, 3), _US, "presidents day|washingtons birthday"),
    ("Mardi Gras", _from_easter(-47), "", "mardi gras|fat tuesday|shrove tuesday"),
    ("Ash Wednesday", _from_easter(-46), "", "ash wednesday"),
    ("Daylight saving time starts", lambda y: _nth(y, 3, 6, 2), _US,
     "daylight saving time start|daylight savings time start|daylight saving time begin|daylight savings start|daylight savings begin|spring forward"),
    ("St. Patrick's Day", _fixed(3, 17), "", "st patricks day|saint patricks day|st pattys day|st paddys day"),
    ("April Fools' Day", _fixed(4, 1), "", "april fools day|april fools"),
    ("Palm Sunday", _from_easter(-7), "", "palm sunday"),
    ("Good Friday", _from_easter(-2), "", "good friday"),
    ("Easter", easter, "Western churches", "easter sunday|easter"),
    ("Earth Day", _fixed(4, 22), "", "earth day"),
    ("Cinco de Mayo", _fixed(5, 5), "", "cinco de mayo"),
    ("Mother's Day", lambda y: _nth(y, 5, 6, 2), _US, "mothers day"),
    ("Memorial Day", lambda y: _nth(y, 5, 0, -1), _US, "memorial day"),
    ("Flag Day", _fixed(6, 14), _US, "flag day"),
    ("Father's Day", lambda y: _nth(y, 6, 6, 3), _US, "fathers day"),
    ("Juneteenth", _fixed(6, 19), _US, "juneteenth"),
    ("Independence Day", _fixed(7, 4), _US, "independence day|fourth of july|4th of july"),
    ("Labor Day", lambda y: _nth(y, 9, 0, 1), _US, "labor day"),
    ("Columbus Day", lambda y: _nth(y, 10, 0, 2), _US, "columbus day|indigenous peoples day"),
    ("Halloween", _fixed(10, 31), "", "halloween"),
    ("Daylight saving time ends", lambda y: _nth(y, 11, 6, 1), _US,
     "daylight saving time end|daylight savings time end|daylight savings end|fall back"),
    ("Veterans Day", _fixed(11, 11), _US, "veterans day"),
    ("Thanksgiving", _THANKS, _US, "thanksgiving day|thanksgiving"),
    ("Black Friday", lambda y: _THANKS(y) + dt.timedelta(days=1), "the day after Thanksgiving", "black friday"),
    ("Cyber Monday", lambda y: _THANKS(y) + dt.timedelta(days=4), "the Monday after Thanksgiving", "cyber monday"),
    ("Christmas Eve", _fixed(12, 24), "", "christmas eve|xmas eve"),
    ("Christmas", _fixed(12, 25), "", "christmas day|christmas|xmas"),
    ("Boxing Day", _fixed(12, 26), "", "boxing day"),
    ("New Year's Eve", _fixed(12, 31), "", "new years eve|nye"),
]
_BY_NAME = {w: (name, rule, note) for name, rule, note, words in _HOLIDAYS for w in words.split("|")}
_H = "(?P<h>" + "|".join(sorted(map(re.escape, _BY_NAME), key=len, reverse=True)) + ")"
_YEAR = r"(?P<y>this year|next year|(?:in )?[12]\d{3})"

_WHEN = re.compile(rf"^(?:when is|when will|whens|when does|when do|what day is|what day does|what date is|what day of the week is|"
                   rf"what day of the month is|date of|date for) (?:we )?{_H}s?(?: be| day)?(?: on)?(?: {_YEAR})?$")
_BARE = re.compile(rf"^{_H}(?: date)? (?P<y>[12]\d{{3}})(?: date)?$|^(?P<h2>{_H[5:-1]}) date$")
_UNTIL = re.compile(r"^(?:how many )?(?P<u>days|weeks)(?: are)?(?: there)?(?: left)? (?:until|till|til|to|before) (?P<d>.+)$"
                    r"|^how (?:(?:long|much longer)(?: is it)? (?:until|till|til|to)|far away is) (?P<d2>.+)$"
                    r"|^(?P<d3>.+) countdown$")
_BETWEEN = re.compile(r"^(?:how many |number of )?(?P<u>days|weeks)(?: are)?(?: there)? (?:between (?P<a>.+) and (?P<b>.+)|from (?P<a2>.+) (?:to|until|till) (?P<b2>.+))$")
_WEEKDAY = re.compile(r"^what (?:day of the week|day|weekday) (?P<t>is|was|will|does)(?: it)? (?P<d>.+?)(?: be| on| fall on| land on)?$")
_SHIFT = re.compile(r"^(?:what (?:is|was|day is|day was|date is|date was|will be) )?(?P<n>\d{1,6}|a|one) (?P<u>day|week|month|year)s? "
                    r"(?:(?P<from>from|after|before) (?P<d>.+)|(?P<ago>ago))$")

_ORD = r"(?:st|nd|rd|th)?"
_MON = "(?P<m>" + "|".join(sorted(_MONTH, key=len, reverse=True)) + ")"
_DATE_FORMS = [
    re.compile(r"^(?P<y>\d{4})-(?P<mn>\d{1,2})-(?P<d>\d{1,2})$"),
    re.compile(r"^(?P<mn>\d{1,2})/(?P<d>\d{1,2})/(?P<y>\d{4})$"),                     # the US order, month first
    re.compile(rf"^{_MON} (?P<d>\d{{1,2}}){_ORD}(?: (?P<y>\d{{4}}))?$"),
    re.compile(rf"^(?P<d>\d{{1,2}}){_ORD}(?: of)? {_MON}(?: (?P<y>\d{{4}}))?$"),
]


def _norm(q: str) -> str:
    t = q.lower().replace("’", "'").replace("'", "").strip().rstrip("?!. ")
    t = re.sub(r"(?<=[a-z])\.", "", t).replace(",", " ")           # "st. patrick", "july 4, 2027"
    return " ".join(w for w in t.split() if w != "the" or "day of the" in t)


def _long(d: dt.date, year: bool = True) -> str:
    return f"{d:%A}, {d:%B} {d.day}" + (f", {d.year}" if year else "")


def _n(n: int, unit: str) -> str:
    return f"{n:,} {unit}" + ("" if n == 1 else "s")


def _next(rule, today: dt.date) -> dt.date:
    d = rule(today.year)
    return d if d >= today else rule(today.year + 1)


def _ok(year: int) -> bool:
    return YEARS[0] <= year <= YEARS[1]


def _holiday_year(y: str | None, rule, today: dt.date) -> dt.date | None:
    if not y:
        return _next(rule, today)
    year = today.year if y == "this year" else today.year + 1 if y == "next year" else int(y[-4:])
    return rule(year) if _ok(year) else None


def _day(text: str, today: dt.date, past: bool = False) -> tuple[dt.date, str] | None:
    """A date or a holiday in words -> (the date, its name or ""). Without a year: the next one, or the last (past)."""
    t = text.strip()
    if t in ("today", "now"):
        return today, ""
    if t == "tomorrow":
        return today + dt.timedelta(days=1), ""
    m = re.fullmatch(rf"{_H}(?: {_YEAR})?", t)
    if m:
        name, rule, _ = _BY_NAME[m["h"]]
        d = _holiday_year(m["y"], rule, today)
        if d and past and not m["y"] and d > today:
            d = rule(today.year) if rule(today.year) <= today else rule(today.year - 1)
        return (d, name) if d else None
    for rx in _DATE_FORMS:
        m = rx.match(t)
        if not m:
            continue
        g = m.groupdict()
        month = int(g["mn"]) if g.get("mn") else _MONTH[g["m"]]
        try:
            if g.get("y"):
                return (dt.date(int(g["y"]), month, int(g["d"])), "") if _ok(int(g["y"])) else None
            years = range(today.year, today.year - 9, -1) if past else range(today.year, today.year + 9)
            for year in years:                                  # February 29: the nearest year that has one
                try:
                    d = dt.date(year, month, int(g["d"]))
                except ValueError:
                    continue
                if (d <= today) if past else (d >= today):
                    return d, ""
        except ValueError:
            return None
        return None
    return None


def _away(d: dt.date, today: dt.date) -> str:
    n = (d - today).days
    return "today" if n == 0 else "tomorrow" if n == 1 else "yesterday" if n == -1 else \
        f"in {_n(n, 'day')}" if n > 0 else f"{_n(-n, 'day')} ago"


def _out(answer: str, title: str, *detail: str) -> dict:
    return {"answer": answer, "title": title, "detail": " · ".join(x for x in detail if x), "question": "calendar"}


def _holiday_answer(word: str, y: str | None, today: dt.date) -> dict | None:
    name, rule, note = _BY_NAME[word]
    d = _holiday_year(y, rule, today)
    return _out(_long(d), name, _away(d, today), note) if d else None


def _count(a: dt.date, b: dt.date, unit: str) -> str:
    n = abs((b - a).days)
    if unit != "weeks":
        return _n(n, "day")
    w, r = divmod(n, 7)
    return _n(w, "week") + (f", {_n(r, 'day')}" if r else "") if w else _n(n, "day")


def _add(d: dt.date, n: int, unit: str) -> dt.date:
    if unit in ("day", "week"):
        return d + dt.timedelta(days=n * (7 if unit == "week" else 1))
    months = d.year * 12 + d.month - 1 + n * (12 if unit == "year" else 1)
    year, month = divmod(months, 12)
    if not _ok(year):
        raise ValueError("out of range")
    last = 31
    while True:                                                 # January 31 plus a month is the end of February
        try:
            return dt.date(year, month + 1, min(d.day, last))
        except ValueError:
            last -= 1


def answer(q: str, now: dt.datetime | None = None) -> dict | None:
    if not q or len(q) > 80:
        return None
    from zoneinfo import ZoneInfo
    now = now or dt.datetime.now(dt.timezone.utc)
    today = now.astimezone(ZoneInfo(DATES_TZ)).date()
    t = _norm(q)
    try:
        return _answer(t, today)
    except (ValueError, OverflowError):                         # a date that does not exist or is out of range
        return None


def _answer(t: str, today: dt.date) -> dict | None:
    m = _WHEN.match(t)
    if m:
        return _holiday_answer(m["h"], m["y"], today)
    m = _BARE.match(t)
    if m:
        if m["h2"]:
            return _holiday_answer(m["h2"], None, today)
        return _holiday_answer(m["h"], m["y"], today) if int(m["y"]) >= today.year else None
    since = f"counted from {_long(today, False)}"
    m = _BETWEEN.match(t)
    if m:
        a, b = _day(m["a"] or m["a2"], today), _day(m["b"] or m["b2"], today)
        if not a or not b:
            return None
        return _out(_count(a[0], b[0], m["u"]), f"{_long(a[0])} to {_long(b[0])}")
    m = _UNTIL.match(t)
    if m:
        got = _day(m["d"] or m["d2"] or m["d3"], today)
        if not got or got[0] < today or (m["d"] or m["d2"] or m["d3"]) in ("today", "now"):
            return None
        d, name = got
        return _out("Today" if d == today else _count(today, d, m["u"] or "days"), f"Until {name or _long(d)}", _long(d) if name else "", since)
    m = _SHIFT.match(t)
    if m:
        n = 1 if m["n"] in ("a", "one") else int(m["n"])
        base = (today, "") if m["ago"] else _day(m["d"], today)
        if not base or n > MAX_COUNT:
            return None
        back = bool(m["ago"]) or m["from"] == "before"
        d = _add(base[0], -n if back else n, m["u"])
        if not _ok(d.year):
            return None
        said = "ago" if m["ago"] else f"{m['from']} {base[1] or ('today' if m['d'] in ('today', 'now') else _long(base[0]))}"
        return _out(_long(d), f"{_n(n, m['u'])} {said}", since if m["ago"] or m["d"] in ("today", "now") else "")
    m = _WEEKDAY.match(t)
    if m and m["d"] not in ("today", "now", "tomorrow"):
        got = _day(m["d"], today, past=m["t"] == "was")
        if got:
            return _out(f"{got[0]:%A}", got[1] or f"{got[0]:%B} {got[0].day}, {got[0].year}", _long(got[0]) if got[1] else "", _away(got[0], today))
    return None
