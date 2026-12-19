"""Recent earthquakes for a search that asks about them: "earthquake today", "earthquake near me", "earthquake in japan".

    parse(q) -> {"where": "" | "near" | "us" | "<place words>"} or None
    card(asked, rows, fetched, now, near) -> an info card or None

The list is the U.S. Geological Survey's, kept by the news poller (news/quakes.py); nothing is fetched for a search. Rules:
  * the past seven days, magnitude 2.5 and up. Everywhere: 4.5 and up, the ones people ask about
  * a place must be in USGS's own words for the event. None there = no card, and an ordinary search: "san francisco earthquake" is
    the one of 1906 unless one just happened
  * "near me" needs the place the visitor shared; then an empty list is said as it is, with what the list covers
  * one USGS expects harm from (its yellow, orange and red impact alerts) leads the list for HARM_S, so that five small newer ones
    do not push out the one in the news
  * a list last fetched over STALE_S ago is not shown
"""
from __future__ import annotations

import math
import re

import info_card

STALE_S = 3 * 3600
SHOWN = 5
HARM_S = 3 * 86400
WORLD_MAG = 4.5
NEAR_KM = 320                  # 200 miles
SOURCE = "U.S. Geological Survey"
MAP = "https://earthquake.usgs.gov/earthquakes/map/"
NOTE = "Magnitude 2.5 and up, past 7 days. First reports are often corrected."

STATES = {"al": "alabama", "ak": "alaska", "az": "arizona", "ar": "arkansas", "ca": "california", "co": "colorado", "ct": "connecticut", "de": "delaware", "fl": "florida",
          "ga": "georgia", "hi": "hawaii", "id": "idaho", "il": "illinois", "in": "indiana", "ia": "iowa", "ks": "kansas", "ky": "kentucky", "la": "louisiana", "me": "maine",
          "md": "maryland", "ma": "massachusetts", "mi": "michigan", "mn": "minnesota", "ms": "mississippi", "mo": "missouri", "mt": "montana", "ne": "nebraska", "nv": "nevada",
          "nh": "new hampshire", "nj": "new jersey", "nm": "new mexico", "ny": "new york", "nc": "north carolina", "nd": "north dakota", "oh": "ohio", "ok": "oklahoma",
          "or": "oregon", "pa": "pennsylvania", "ri": "rhode island", "sc": "south carolina", "sd": "south dakota", "tn": "tennessee", "tx": "texas", "ut": "utah",
          "vt": "vermont", "va": "virginia", "wa": "washington", "wv": "west virginia", "wi": "wisconsin", "wy": "wyoming", "pr": "puerto rico"}
_US = set(STATES.values())
_WHEN = r"(?: (?:today|now|right now|just now|tonight|this morning|last night|yesterday|this week|live|map|update|updates|news|tracker|usgs|list|alert|alerts))*"
_Q = r"(?:earth ?quakes?|quakes?|tremors?)"
_RX = [re.compile(p) for p in (
    rf"(?:(?:what|when|where) (?:is|was|were|are) )?(?:the )?(?:(?:usgs|latest|recent|last|current|live|new|today'?s|biggest) )*{_Q}{_WHEN}(?: (?P<near>(?:near|around|by) (?:me|here)|in my area|nearby))?{_WHEN}",
    rf"(?:was|is|did|were|are|has) (?:that|there|it|we|i|you|anyone|anybody)(?: (?:just|been|have|feel|felt|get|had|else))*(?: an?| any)? {_Q}{_WHEN}(?: (?P<near>(?:near|around|by) (?:me|here)|in my area|nearby|here))?{_WHEN}",
    rf"(?:(?:was|is|did|were|are) (?:there|it|we)(?: (?:just|have))*(?: an?| any)? )?(?:(?:usgs|latest|recent|last|current|live|new|today'?s) )*{_Q}{_WHEN} (?:in|near|around|off|at) (?P<x>[a-z][a-z .'-]{{1,40}}?){_WHEN}",
    rf"(?:(?:latest|recent|last|current|live|new) )?(?P<y>[a-z][a-z .'-]{{1,40}}?) {_Q}{_WHEN}",
    rf"(?:(?:latest|recent|last|current|live|new) )?{_Q}{_WHEN} (?P<z>[a-z][a-z .'-]{{1,40}}?){_WHEN}",
)]
# another sense, or about earthquakes rather than a list of them
_OTHER = re.compile(r"\b(insurance|kit|drill|lyrics|movie|film|song|cast|causes?|why|how|what (?:is|are) an?|definition|meaning|scale|safety|prepar\w+|proof|game|minecraft|band|album|"
                    r"san andreas|jose|youth|biggest ever|worst|largest|deadliest|history|facts|for kids|fault|fortnite|marvel|dc|bird|roblox|steel|relief|damage)\b")
_NOT_PLACE = frozenset("an a the my your big small major minor first second great strong strongest megathrust undersea underwater slow deep after before ice mars moon star fire".split())


def parse(q: str) -> dict | None:
    t = " ".join(re.sub(r"[^a-z0-9'.\- ]", " ", (q or "").lower().replace("’", "'")).split()).rstrip(". ")
    if len(t) > 80 or not re.search(_Q, t) or _OTHER.search(t) or re.search(r"\d", t):
        return None
    for rx in _RX:
        m = rx.fullmatch(t)
        if not m:
            continue
        g = m.groupdict()
        if g.get("near"):
            return {"where": "near"}
        x = re.sub(r"^the ", "", " ".join((g.get("x") or g.get("y") or g.get("z") or "").split()))
        if x in ("me", "here", "my area"):
            return {"where": "near"}
        if x in ("us", "usa", "united states", "america", "u.s", "u.s."):
            return {"where": "us"}
        if x and any(w in _NOT_PLACE for w in x.split()):
            return None
        return {"where": "" if x in ("world", "the world") else STATES.get(x, x)}
    return None


def spelled(place: str) -> str:
    """"5 km NW of The Geysers, CA" -> "5 km nw of the geysers, california"."""
    head, _, last = place.lower().rpartition(", ")
    return (f"{head}, " if head else "") + {"mx": "mexico"}.get(last, STATES.get(last, last))


def _there(place: str, where: str) -> bool:
    p = spelled(place)
    if where == "us":
        return p.rpartition(", ")[2] in _US
    if where in _US or p.rpartition(", ")[2] == where:              # a state: "washington" is not a town of that name elsewhere
        return p.rpartition(", ")[2] == where
    words = set(re.findall(r"[a-z]+", p.split(" of ", 1)[-1]))
    return all(w in words for w in re.findall(r"[a-z]+", where))


def km(a: tuple[float, float], b: tuple[float, float]) -> float:
    la, lb = math.radians(a[0]), math.radians(b[0])
    h = math.sin((lb - la) / 2) ** 2 + math.cos(la) * math.cos(lb) * math.sin(math.radians(b[1] - a[1]) / 2) ** 2
    return 12742 * math.asin(min(1.0, math.sqrt(h)))


def card(asked: dict, rows: list[tuple], fetched: float, now: float, near: tuple[float, float] | None = None) -> dict | None:
    """rows: (at, mag, place, lat, lon, felt, url, alert), newest first."""
    if now - fetched > STALE_S:
        return None
    where = asked["where"]
    rows = [r for r in rows if now - r[0] < 7 * 86400]
    rows.sort(key=lambda r: not (r[7] in _HARM and now - r[0] < HARM_S))            # stable: newest first within each
    if where == "near":
        if near is None:
            return None
        far = [(km(near, (r[3], r[4])), r) for r in rows]
        pick = [(d, r) for d, r in far if d <= NEAR_KM]
        title = "Earthquakes within 200 miles of you" if pick else "No earthquakes listed within 200 miles of you"
        out = [_row(r, f"{d / 1.609:.0f} miles from you") for d, r in pick[:SHOWN]]
        note = NOTE + ("" if pick else " Smaller ones are not in this list.")
    elif where:
        pick = [r for r in rows if _there(r[2], where)]
        if not pick:
            return None
        title, out, note = "Earthquakes in " + ("the United States" if where == "us" else _title(where)), [_row(r) for r in pick[:SHOWN]], NOTE
    else:
        pick = [r for r in rows if r[1] >= WORLD_MAG]
        if not pick:
            return None
        title, out, note = "Latest earthquakes", [_row(r) for r in pick[:SHOWN]], NOTE.replace("2.5", "4.5")
    return info_card.card("quakes", title, out, SOURCE, MAP, note, fetched)


def _title(s: str) -> str:
    return " ".join(w if w in ("of", "the", "and") else w.capitalize() for w in s.split())


_HARM = {"yellow": "some damage possible", "orange": "significant damage likely", "red": "extensive damage probable"}


def miles(place: str) -> str:
    """"15 km NW of Pinnacles, CA" -> "9 miles NW of Pinnacles, CA"."""
    m = re.match(r"(\d+) km (?=[NSEW]+ of )", place)
    if not m:
        return place[:1].upper() + place[1:]
    n = round(int(m[1]) / 1.609)
    return (f"{n} miles " if n > 1 else "1 mile " if n else "Less than a mile ") + place[m.end():]


def _row(r: tuple, extra: str = "") -> dict:
    felt = f"{r[5]:,} people reported feeling it" if r[5] and r[5] >= 10 else ""
    harm = f"USGS: {_HARM[r[7]]}" if r[7] in _HARM else ""
    return info_card.row(miles(r[2]), f"{r[1]:.1f}", " · ".join(x for x in (extra, harm, felt) if x), r[0], r[6])
