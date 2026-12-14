"""Product recall notices for a search that asks about one: "nutribullet recall", "is the halo power bank recalled".

    parse(q) -> {"words": [...], "year": int or None} or None      ({"words": []} = the newest notices)
    card(asked, rows, total, fetched, now) -> the card or None

The notices are CPSC's, kept by the news poller (news/recalls.py); nothing is fetched for a search. Rules:
  * a card says which notices match and links each to CPSC. It never says a thing is safe or "not recalled": no match is
    no card, and an ordinary search
  * every word asked must be in the notice (its title, product or maker), so "toyota camry recall" finds nothing here
  * CPSC does not cover food, medicine or road vehicles; a search for only such a word has no card, and the card says so
  * notices last fetched over STALE_D days ago are not shown
"""
from __future__ import annotations

import datetime as dt
import re

STALE_D = 7
SHOWN = 3
SCOPE = "CPSC covers household products, not food, medicine or road vehicles."

_RX = [re.compile(p) for p in (
    r"^(?:is|are|was|were|has|have|did) (?:there (?:a |any )?(?:recalls? )(?:on|for|of) )?(?P<x>.+?)(?: (?:been|being|be|get|got))?(?: (?:recalled|recall|under recall|on recall))?$",
    r"^(?:(?:latest|recent|new|current|newest) )?(?:product |safety |cpsc |consumer )*recalls?(?: (?:on|for|of|list|notices?|today|this week|this month))?(?: (?P<x>.+))?$",
    r"^(?P<x>.+?) (?:product |safety |cpsc )?(?:recall|recalls|recalled|recall notice|recall list|recall check)(?: (?P<y>20\d\d))?$",
)]
# "recall" in another sense
_OTHER = re.compile(r"\b(total recall|recall (?:election|vote|petition|memory|app|feature|plaud)|memory recall|windows recall|microsoft recall|active recall|(?:i|you|we|they|can'?t|cannot|don'?t) recall|^recall$|"
                    r"free recall|recall (?:meaning|definition|synonym|rate|precision)|precision|email|outlook|message|governor|mayor|lyrics|movie|film|cast)\b")
_STOP = frozenset("a an the of on for in to and or my your any is are was were there been with from by has have had did do does list lists notice notices "
                  "product products item items brand consumer safety cpsc usa us latest recent new current check number numbers today now why when what "
                  "which being be get got still recall recalls recalled lately this week month year".split())
# other agencies' things: alone, or with nothing but each other, they are not CPSC's to answer
_ELSEWHERE = frozenset("food foods meat beef chicken pork turkey egg eggs milk cheese lettuce romaine spinach salad onion onions carrot carrots cucumber "
                       "cucumbers fruit vegetable vegetables ice cream butter water drug drugs medicine medication medicines eye drops vitamin vitamins "
                       "car cars vehicle vehicles truck trucks suv auto airbag airbags tire tires van pet dog cat formula baby infant fda usda nhtsa".split())


_SAME = {w: g for g in (("bike", "bicycle"), ("bikes", "bicycles"), ("tv", "television"), ("ebike", "electric bicycle", "e bike"), ("crib", "cribs"),
                        ("fridge", "refrigerator"), ("stroller", "strollers")) for w in g if " " not in w}


def parse(q: str) -> dict | None:
    t = " ".join(re.sub(r"[^a-z0-9&'.\- ]", " ", (q or "").lower().replace("’", "'")).rstrip(". ").split())
    if len(t) > 90 or not re.search(r"\brecall(s|ed)?\b", t) or _OTHER.search(t):
        return None
    for rx in _RX:
        m = rx.match(t)
        if not m:
            continue
        raw = re.findall(r"[a-z0-9]+", (m.group("x") or "").replace("'s", "").replace("'", ""))
        year = next((int(w) for w in raw + [m.groupdict().get("y") or ""] if re.fullmatch(r"20\d\d", w)), None)
        words = [w for w in raw if w not in _STOP and not re.fullmatch(r"20\d\d", w)]
        if words and all(w in _ELSEWHERE for w in words):
            return None
        if not words and raw and year is None and not all(w in _STOP for w in raw):
            return None
        return {"words": words[:8], "year": year}
    return None


def match(words: list[str]) -> str:
    """The FTS5 query: every word, each quoted, so nothing typed is ever an operator."""
    return " AND ".join("(" + " OR ".join(f'"{x}"' for x in _SAME.get(w, (w,))) + ")" for w in words)


def units(s: str) -> str:
    """"About 31.5 million (In addition, about 782,914 were sold in Canada)" -> "About 31.5 million units"; "" if it is not a plain count."""
    t = re.sub(r"\s*\(.*", "", s or "").strip().rstrip(".;,")
    return f"{t} units" if re.fullmatch(r"(?:(?:about|approximately|over|nearly|more than) )?\d[\d,.]*(?: (?:million|thousand))?", t, re.I) else ""


def card(asked: dict, rows: list[tuple], total: int, fetched: float, now: float) -> dict | None:
    """rows: (date, title, product, hazard, remedy, units, url), newest first."""
    if not rows or now - fetched > STALE_D * 86400:
        return None
    items = [{"date": r[0], "title": r[1], "remedy": r[4], "units": units(r[5]), "url": r[6]} for r in rows[:SHOWN]]
    return {"kind": "recalls", "for": " ".join(asked["words"]), "total": total, "items": items, "source": "U.S. Consumer Product Safety Commission",
            "checked": dt.datetime.fromtimestamp(fetched, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "scope": SCOPE}
