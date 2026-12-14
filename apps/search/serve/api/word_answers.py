"""Word answers from a file on the box: a definition ("define ephemeral"), synonyms and opposites ("synonym for
happy"), a spelling ("how do you spell necessary").

    parse(q) -> the word asked about, or None
    answer(q, store) -> {"answer", "title", "detail", "question": "word"} or None

The file is words.sqlite (tools/build_words.py, SEARCH_WORDS): Open English WordNet 2025, CC BY 4.0, built on Princeton
WordNet. The definitions are shown as written, never reworded, and the answer names the source. Only a search that asks
for a meaning is answered: a bare word is an ordinary search. A word the file does not hold has no answer, so "bohemian
rhapsody meaning" stays a search. Standard library only; nothing is fetched.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading

APP_ID = 0x4C535744            # "LSWD"
FORMAT = 1
CREDIT = "Open English WordNet, CC BY 4.0"
MAX_DETAIL = 420               # whole definitions up to about this many characters; the first is always shown
POS = {"n": "noun", "v": "verb", "a": "adjective", "r": "adverb"}

_WORD = r"(?P<w>[a-z][a-z' .-]{0,38}[a-z.])"
_ASK = [re.compile(p) for p in (
    rf"^(?:define|definition of|define the word|definition of the word|dictionary definition of) {_WORD}$",
    rf"^(?:what is |what's |whats )?(?:the )?(?:meaning|definition) of (?:the (?:word|term) )?{_WORD}$",
    rf"^what (?:does|do|is) (?:the (?:word|term) )?{_WORD} (?:mean|stand for|supposed to mean)$",
    rf"^{_WORD} (?:definition|meaning|meanings|define|dictionary definition|word meaning|meaning in english|definition in english)$",
)]
# asked in these words, but not about the word
_TITLES = {"life", "christmas", "easter"}            # "the meaning of life" is a question, and a film
_PICTURE = {"high", "standard", "ultra high", "full high", "low"}      # "high definition" is a screen
_OF = re.compile(r"^(?:what is |what's |whats )?(?:the )?meaning of ")


def parse(q: str) -> str | None:
    if not q or len(q) > 90:
        return None
    t = " ".join(q.lower().replace("’", "'").replace('"', " ").strip().rstrip("?!. ").split())
    for rx in _ASK:
        m = rx.match(t)
        if m:
            w = m["w"].strip()
            if (w in _TITLES and _OF.match(t)) or (w in _PICTURE and t == f"{w} definition"):
                return None
            return w
    return None


_SYN = [re.compile(p) for p in (rf"^(?:what is |what's |whats )?(?:a |an |another |the |some )?(?P<k>synonyms?|antonyms?|opposites?|(?:other |another )?words?(?= for)|similar words?(?= to)) (?:for|of|to) (?:the word )?{_WORD}$",
                                rf"^{_WORD} (?P<k>synonyms?|antonyms?|opposites?)$",
                                rf"^what(?:'s| is) (?P<k>another word|the opposite) (?:for|of) (?:the word )?{_WORD}$")]
_SPELL = re.compile(r"^(?:how (?:(?:do|would) (?:you|i|we)|to) spell|(?:what is the |what's the )?(?:correct |right )?spelling of) (?:the word )?(?P<w>[a-z'-]{2,40})(?: correctly| right)?$"
                    r"|^how is (?:the word )?(?P<w2>[a-z'-]{2,40}) (?:spelled|spelt)$")


def _clean(q: str) -> str:
    return " ".join((q or "").lower().replace("’", "'").replace('"', " ").strip().rstrip("?!. ").split())


def parse_related(q: str) -> tuple[str, str] | None:
    """("synonym" or "opposite", the word)."""
    t = _clean(q)
    for rx in _SYN if len(t) <= 90 else ():
        m = rx.match(t)
        if m:
            return ("opposite" if m["k"].startswith(("ant", "opp", "the opp")) else "synonym"), m["w"].strip()
    return None


def parse_spelling(q: str) -> str | None:
    t = _clean(q)
    m = _SPELL.match(t) if len(t) <= 90 else None
    return (m["w"] or m["w2"]) if m else None


def related(q: str, store: "Store") -> dict | None:
    asked = parse_related(q)
    e = store.get(asked[1]) if asked else None
    r = store.related(e["w"]) if e else None
    if not r:
        return None
    if asked[0] == "opposite":
        return {"answer": ", ".join(r["o"][:5]), "title": f"Opposite of {e['w']}", "detail": CREDIT, "question": "word"} if r["o"] else None
    if not r["s"]:
        return None
    first, *more = r["s"]
    return {"answer": ", ".join(first[2][:6]), "title": f"Synonyms of {e['w']}", "question": "word",
            "detail": " · ".join([f"{POS[first[0]]}: {first[1]}"] + [f"{POS[p]} ({d}): {', '.join(ws[:4])}" for p, d, ws in more[:2] if len(d) <= 90] + [CREDIT])}


def spelling(q: str, store: "Store") -> dict | None:
    """The word as the dictionary has it; for a misspelling the one word a single slip away (a letter more, less, other, or two swapped)."""
    w = parse_spelling(q)
    if not w or len(w) < 3:
        return None
    if store.known(w):
        right = w
    else:
        abc = "abcdefghijklmnopqrstuvwxyz"
        cuts = [(w[:i], w[i:]) for i in range(len(w) + 1)]
        # the likeliest slips first: two letters swapped, then a letter too many, missing or wrong; two candidates of a kind are no answer
        right = None
        for near in ((a + b[1] + b[0] + b[2:] for a, b in cuts if len(b) > 1), [a + b[1:] for a, b in cuts if b] + [a + c + b for a, b in cuts for c in abc],
                     (a + c + b[1:] for a, b in cuts if b for c in abc)) if len(w) >= 5 else ():
            found = {x for x in near if store.known(x)}
            if found:
                right = found.pop() if len(found) == 1 else None
                break
        if not right:
            return None
    return {"answer": right, "title": "-".join(right), "detail": CREDIT, "question": "word"}


def _singular(w: str) -> list[str]:
    """The words a regular plural or -s verb may come from: "dogs" -> dog, "berries" -> berry, "boxes" -> box."""
    if len(w) < 4 or not w.endswith("s") or w.endswith("ss"):
        return []
    return ([w[:-3] + "y"] if w.endswith("ies") else []) + [w[:-1]] + ([w[:-2]] if w.endswith("es") else [])


class Store:
    """words.sqlite, read-only, one connection per thread. words(key, body): body = JSON
    {"w": the word as written, "p": pronunciation or "", "s": [[part of speech, [definition, ...]], ...]}
    forms(form, key): "ran" -> "run"."""

    def __init__(self, path: str):
        self.path = path
        self._local = threading.local()
        if self.db.execute("PRAGMA application_id").fetchone()[0] != APP_ID or self.db.execute("PRAGMA user_version").fetchone()[0] != FORMAT:
            raise RuntimeError(f"{path}: not a words file of format {FORMAT}")

    @property
    def db(self) -> sqlite3.Connection:
        c = getattr(self._local, "db", None)
        if c is None:
            c = self._local.db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False)
        return c

    def known(self, word: str) -> bool:
        return any(self.db.execute(q, (word,)).fetchone() for q in ("SELECT 1 FROM words WHERE key = ?", "SELECT 1 FROM forms WHERE form = ?"))

    def related(self, word: str) -> dict | None:
        """None too for a file made before the synonyms (2026-12-14), which has no such table."""
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE name = 'related'").fetchone():
            return None
        row = self.db.execute("SELECT body FROM related WHERE key = ?", (word,)).fetchone()
        return json.loads(row[0]) if row else None

    def get(self, word: str) -> dict | None:
        sql = "SELECT body FROM words WHERE key = ?"
        row = self.db.execute(sql, (word,)).fetchone()
        if not row:
            base = self.db.execute("SELECT key FROM forms WHERE form = ?", (word,)).fetchone()
            for key in [base[0]] if base else _singular(word):
                row = self.db.execute(sql, (key,)).fetchone()
                if row:
                    break
        return json.loads(row[0]) if row else None


def answer(q: str, store: Store) -> dict | None:
    other = related(q, store) or spelling(q, store)
    if other:
        return other
    word = parse(q)
    e = store.get(word) if word else None
    if not e:
        return None
    shown, size, at = [], 0, 0
    senses = [(POS[p], ds) for p, ds in e["s"]]
    while at < max(len(ds) for _, ds in senses) and len(shown) < 4:      # each part of speech's first sense, then the second ones
        for name, ds in senses:
            if at < len(ds) and len(shown) < 4 and (not shown or size + len(ds[at]) <= MAX_DETAIL):
                shown.append((name, ds[at]))
                size += len(ds[at])
        at += 1
    return {"answer": e["w"], "title": f"/{e['p']}/" if e["p"] else "", "question": "word",
            "detail": " · ".join([f"{name}: {d}" for name, d in shown] + [CREDIT])}
