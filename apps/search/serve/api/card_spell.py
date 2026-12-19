"""A slip in the word that asks for a card (audit 2026-12-18): "weathr tomorow nyc" had no weather card, because the
name corrector (stage_base.correct_query) only respells to a known name and a slip in an everyday word is no name.

    fix(q, known) -> q with each slipped card word respelt, or None when nothing was respelt

Only the words that ask for a card are respelt, never a name or a word in its own right (known(word) is True for a word
the words file holds), and the caller uses the respelt query only for the cards, only when the query as typed gave none:
the result list is the typed query's. Standard library only.
"""
from __future__ import annotations

import re

CARD_WORDS = frozenset("""
weather forecast temperature tomorrow tonight today weekend radar
define definition meaning synonym synonyms antonym antonyms opposite spell spelling pronounce pronunciation
calories nutrition protein carbs
convert conversion celsius fahrenheit kilometers kilograms pounds ounces inches centimeters meters miles gallons liters
exchange currency mortgage percent
sunrise sunset moonrise eclipse tides earthquake earthquakes recall recalls
holiday holidays thanksgiving christmas halloween easter hanukkah passover ramadan
standings schedule airport delays
""".split())

_TOKEN = re.compile(r"[a-z]+")


def _within(a: str, b: str, most: int) -> bool:
    """Damerau-Levenshtein (adjacent swaps count once) distance of a and b is at most `most`."""
    if abs(len(a) - len(b)) > most:
        return False
    prev2, prev = None, list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = a[i - 1] != b[j - 1]
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if prev2 is not None and i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        if min(cur) > most:
            return False
        prev2, prev = prev, cur
    return prev[-1] <= most


def respell(word: str) -> str | None:
    """The one card word this word is a slip of, or None (none, or more than one at the same reach)."""
    if len(word) < 4 or word in CARD_WORDS:
        return None
    most = 1 if len(word) < 8 else 2
    near = [w for w in CARD_WORDS if w[0] == word[0] or most > 1 or len(word) >= 6]
    hits = [w for w in near if _within(word, w, most)]
    if len(hits) != 1:
        hits = [w for w in hits if _within(word, w, 1)] if len(hits) > 1 else hits
    return hits[0] if len(hits) == 1 else None


def fix(q: str, known=lambda w: False) -> str | None:
    words = (q or "").lower().split()
    if not words or len(words) > 8:
        return None
    out, changed = [], False
    for w in words:
        bare = w.strip("?!.,")
        new = respell(bare) if _TOKEN.fullmatch(bare) and not known(bare) else None
        if new:
            out.append(new)
            changed = True
        else:
            out.append(w)
    return " ".join(out) if changed else None
