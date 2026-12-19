"""A person's films or albums: "movies with tom hanks", "films directed by greta gerwig", "queen albums".

    parse(q) -> {"role": "cast" | "director" | "film" | "album", "name": words, "bare": bool} or None
    card(asked, Store(path)) -> an info card, or None when the name is not certain or has too few works
    year_card(q, facts store, lookups) -> an info card for "films 1982", "80s horror movies", "best albums of 1977" or None (the release's facts.sqlite)

The file is works.sqlite (tools/build_works.py, SEARCH_WORKS), from Wikidata (CC0): films and albums that have an English Wikipedia
article, with the year and who directed, appears in or performed them. Nothing is fetched for a search. Rules:
  * the card names the person in full, so the reader sees who was meant. Two people of one name: the one whose works are known far
    better, else no card
  * a surname alone only for a director ("nolan movies"), and only where one director of that name stands out
  * Wikidata keeps voice roles in another field, which is not in the file: the card says so
  * songs and TV shows are not in the file, so "songs by queen" has no card
  * "records" is not read as albums: "death records" and "police records" are papers, not bands
  * "new movies with ..." has no card: the file is up to a few weeks old
"""
from __future__ import annotations

import calendar
import re
import sqlite3
import threading
import time
import unicodedata
import urllib.parse

import info_card

APP_ID, FORMAT = 0x6C6F776B, 1                 # "lowk"
CLEAR = 3                                      # of two people with one name, the better known must be this many times ahead
MIN_WORKS, MIN_BARE = 2, 3
SINGLE_FAME = 150                              # a one-word name ("cher", "queen") needs works this well known together (Wikipedia languages)

_F = r"(?:movies?|films?|filmography)"
_A = r"(?:albums?|discography)"
_LEAD = re.compile(r"^(?:(?:what|which) (?:are|were) |(?:show|give|tell) me |a |the |all |all of |list of |best |top \d+ |top |good |great |famous |popular |every )+")
_FORMS = [(role, re.compile("^" + p + "$")) for role, p in (
    ("director", rf"{_F} (?:that (?:were |are )?|which (?:were |are )?)?directed by (.+)"), ("director", r"(?:what|which) (?:movies|films) (?:did|has) (.+?) (?:direct|directed)"),
    ("cast", rf"{_F} (?:with|starring|featuring|that star|that stars) (.+)"), ("cast", rf"(?:what|which) {_F} (?:is|was|has|did) (.+?) (?:in|been in|play in|star in|act in|appear in|starred in)"),
    ("cast", rf"{_F} (.+?) (?:is|was|has been|starred|stars|acted|played|appeared) in"),
    ("film", rf"{_F} (?:by|of|from) (.+)"), ("film", rf"(.+?) {_F}"),
    ("album", rf"{_A} (?:by|of|from) (.+)"), ("album", r"(?:what|which) albums (?:did|has) (.+?) (?:make|made|record|recorded|release|released)"), ("album", rf"(.+?) {_A}"))]
# not a name, whatever a person is called
_NOT = set("""action adventure animated anime animation biographical black blues bollywood british cartoon children childrens christian christmas classic comedy comedies
comic concept country crime cult disaster disney documentary double dvd drama electronic family fantasy favorite favourite feature folk foreign free french funny gospel
grunge halloween heist hip hop hindi holiday horror independent indian indie italian japanese jazz kids korean kung fu latest latin live lost love marvel martial metal
music musical mystery new netflix noir old online oscar photo picture pixar pop punk r&b rap recent reggae rock romance romantic scary science sci fi short silent similar
soul soundtrack sports spy studio summer superhero telugu tamil teen thriller todays tonight tv upcoming vampire vinyl war watch western world zombie records record this that
year week month near me these those good bad 4k imax blu ray hulu hbo amazon prime max showtime theater theaters theatre theatres cinema cinemas stream streaming download rent""".split())


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s.lower().replace("&", " and ").replace("’", "'"))
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = " ".join(re.sub(r"[^\w$+!]+", " ", re.sub(r"(?<=\w)[.'](?=\w)", "", s)).split())
    return s[4:] if s.startswith("the ") and len(s) > 6 else s


def parse(q: str) -> dict | None:
    t = re.sub(r"['’]s\b", "", q.lower()).strip(" ?.!")
    t = " ".join(re.sub(r"[^\w&$+!.'’ -]+", " ", t).split())
    t = _LEAD.sub("", t)
    for role, rx in _FORMS:
        m = rx.match(t)
        if not m:
            continue
        name = norm(m.group(1))
        words = name.split()
        if not 1 <= len(words) <= 6 or len(name) < 2 or name.isdigit() or any(w in _NOT for w in (words if len(words) < 3 else words[:1])) or words[0] in ("with", "by", "about", "like", "in", "on", "for"):
            return None
        return {"role": role, "name": name, "bare": m.start(1) == 0}
    return None


def shown(title: str) -> str:
    """"Apollo 13 (film)" -> "Apollo 13"."""
    return re.sub(r"\s*\([^()]*\)$", "", title) or title


class Store:
    """works.sqlite, read-only, one connection per thread.
    people(id = Wikidata's number, title, key, word)   surnames(key, id)
    works(id, title, kind, year, fame)                 credits(person, role, work)"""

    def __init__(self, path: str):
        self.path = path
        self._local = threading.local()
        if self.db.execute("PRAGMA application_id").fetchone()[0] != APP_ID or self.db.execute("PRAGMA user_version").fetchone()[0] != FORMAT:
            raise RuntimeError(f"{path}: not a works file of format {FORMAT}")
        self.day = self.db.execute("SELECT value FROM meta WHERE key = 'day'").fetchone()[0]

    @property
    def db(self) -> sqlite3.Connection:
        c = getattr(self._local, "db", None)
        if c is None:
            c = self._local.db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False)
        return c

    def people(self, name: str, roles: tuple, surname: bool) -> list[tuple]:
        """[(fame of the works together, number of works, id, title, a dictionary word, role)], best known first; one row a role."""
        where = "p.id IN (SELECT id FROM surnames WHERE key = ?)" if surname else "p.key = ?"
        return self.db.execute(f"SELECT sum(w.fame), count(*), p.id, p.title, p.word, c.role FROM people p JOIN credits c ON c.person = p.id JOIN works w ON w.id = c.work "
                               f"WHERE {where} AND c.role IN ({','.join('?' * len(roles))}) GROUP BY p.id, c.role ORDER BY 1 DESC, p.id", (name, *roles)).fetchall()

    def works(self, person: int, role: str, n: int) -> list[tuple]:
        return self.db.execute("SELECT w.title, w.year FROM credits c JOIN works w ON w.id = c.work WHERE c.person = ? AND c.role = ? ORDER BY w.fame DESC, w.year, w.id LIMIT ?", (person, role, n)).fetchall()


def card(asked: dict, store: Store) -> dict | None:
    roles = {"film": ("director", "cast")}.get(asked["role"], (asked["role"],))
    found = store.people(asked["name"], roles, False)
    single = " " not in asked["name"]
    if not found and single and "director" in roles:
        found = store.people(asked["name"], ("director",), True)
    elif found and single and (found[0][0] < SINGLE_FAME or (found[0][4] and asked["role"] != "album")):
        return None                                                 # "movies with rain", "dogs movies": a word first, a name second
    if not found:
        return None
    fame, n, person, title, _word, role = found[0]
    other = next((f[0] for f in found if f[2] != person), 0)
    if n < (MIN_BARE if asked["bare"] else MIN_WORKS) or fame < CLEAR * other:
        return None
    name, thing = shown(title), "albums" if role == "album" else "films"
    this_year = time.gmtime().tm_year
    rows = [info_card.row(shown(t), lead=str(y), sub="not released yet" if y > this_year else "", url="https://en.wikipedia.org/wiki/" + urllib.parse.quote(t.replace(" ", "_"), safe="()_,:!'*-./"))
            for t, y in store.works(person, role, info_card.ROWS)]
    note = f"The {len(rows)} best known of {n} {thing} with a Wikipedia article." if n > len(rows) else f"The {thing} that have a Wikipedia article."
    also = next((f[5] for f in found if f[2] == person and f[5] != role and f[1] >= MIN_BARE), "")
    if also:                                                        # "greta gerwig movies": one list is shown, the other is a search away
        note += f' For the films {name} {"directed" if also == "director" else "appears in"}, search "movies {"directed by" if also == "director" else "with"} {name}".'
    return info_card.card("works", {"album": f"Albums by {name}", "director": f"Films directed by {name}", "cast": f"Films with {name}"}[role], rows, "Wikidata",
                          f"https://www.wikidata.org/wiki/Q{person}", note + (" Voice roles are not in this list." if role == "cast" else ""),
                          checked=calendar.timegm(time.strptime(store.day, "%Y%m%d")))


# Films, albums and video games of a year or a decade: the list facts.py keeps, most read first. Elections stay out (the one wanted is
# rarely the most read), and so do words with another everyday meaning ("games 2024", "records 1982", "polls 2026").
YEAR_CLASSES = {"film": "films", "album": "albums", "game": "video games"}
_PLURAL = r"(?:films|movies|albums|video games|videogames)"
_YEAR = r"(?:\d{4}|\d{3}0s|'?\d0s)"
_YEAR_FIRST = re.compile(rf"^(?P<y>{_YEAR}) (?P<rest>(?:[a-z][a-z -]* )?{_PLURAL})$")
_YEAR_LAST = re.compile(rf"^(?:[a-z][a-z -]* )?{_PLURAL} (?:(?:of|from|in|released in|made in) )?(?:the )?{_YEAR}$")     # plural only: "album 1989" and "film 2012" are titles


# Titles a joke keeps widely read ("most read" put one second among the 1990s' sci-fi films): not shown to somebody who asked for a year.
# Such a film is still found by its name.
_SLUR = re.compile(r"nigg|fagg|\bkikes?\b|\btrann(?:y|ies)\b|\bspics?\b|\bchinks?\b", re.I)


def year_query(q: str) -> str | None:
    """The question in the order facts.Facts.parse_list reads ("80s horror movies" -> "horror movies 80s"), or None."""
    if re.match(r"\s*the 1975 albums\b", q.lower()):                       # a band
        return None
    t = _LEAD.sub("", " ".join(q.lower().replace("’", "'").strip(" ?.!").split()))
    m = _YEAR_FIRST.match(t)
    return f"{m.group('rest')} {m.group('y')}" if m else t if _YEAR_LAST.match(t) else None


def year_card(q: str, store, lk) -> dict | None:
    t = year_query(q)
    asked = store.parse_list(t) if t and store else None
    if not asked or asked[0] not in YEAR_CLASSES:
        return None
    cls, genre, lo, hi = asked
    got = store.list_card(cls, genre, lo, hi, lk)
    items = [it for it in got["items"] if not _SLUR.search(it["title"])][:info_card.ROWS] if got else []
    if len(items) < MIN_WORKS:
        return None
    rows = []
    for it in items:
        kind = re.search(r"\(([^()]*)\)$", it["title"])                     # "Thriller (Michael Jackson album)": whose it is
        whose = kind.group(1) if kind and re.fullmatch(r"(?!\d{4} )\S.* (?:album|EP)", kind.group(1)) else ""
        rows.append(info_card.row(shown(it["title"]), lead=str(it["year"]), sub=whose, url="https://en.wikipedia.org/wiki/" + urllib.parse.quote(it["title"].replace(" ", "_"), safe="()_,:!'*-./")))
    thing = YEAR_CLASSES[cls]
    named = f"{genre_word(t)} {thing}".strip()
    when = f"the {lo}s" if hi > lo else str(lo)
    return info_card.card("works", f"{named[0].upper()}{named[1:]} of {when}", rows, "Wikidata", f"https://www.wikidata.org/wiki/{store.class_qid(cls)}",
                          f"The most read on Wikipedia among {thing} with an article there. This is not a ranking of quality.")


def genre_word(t: str) -> str:
    """The genre as it was typed: "sci-fi movies 1982" -> "sci-fi"."""
    return re.split(rf" ?\b{_PLURAL}\b", t, maxsplit=1)[0].strip()
