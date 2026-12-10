"""A passage of scripture, shown in its own card with every version the box holds (owner, 2026-12-07).

    "john 3:16"   "psalm 23"   "1 cor 13:4-7 kjv"   "tehillim 51:3"   "quran 2:255"   "surah al-fatiha"
    "bhagavad gita 2:47"   "dhammapada 183"   "baltimore catechism 6"

parse(q) -> a reference or None; answer(q, store) -> the card or None. The text comes from scripture.sqlite
(tools/build_scripture.py), given by SEARCH_SCRIPTURE; without the file there is no card. Every version of the passage
goes out in the one reply and the page switches between them, so the card needs no second request.

Rules (the house rules of almanac.py and airport_status.py):
  - precision first: every word of the search must be accounted for. A missed card costs nothing; a card on a search
    that did not ask for a passage is a defect. "job 3", "mark 1", "numbers 5", "acts 2" stay ordinary searches: a
    book whose name is an everyday word needs a verse ("job 3:1") or a word that says scripture ("job 3 kjv").
  - a bare "2:255" or "3:16" is never a passage: it is a time or a ratio.
  - only versions whose licence allows it are in the file (apps/search/THIRD-PARTY-LICENSES.md); the text is served
    as built, never cut inside a verse. A passage longer than MAX_VERSES is shown from its first verse and says so.
  - numbering: the Bible is addressed by the English (King James) chapter and verse. The Hebrew text counts some
    chapters and most psalm headings differently ("Psalm 51:1" is 51:3 there); the file maps one to the other, each
    verse carries the number its own version prints, and a search by a Hebrew book name ("tehillim 51:3") or with
    "tanakh" / "jps" / "hebrew" is read in the Hebrew numbering. The Douay-Rheims numbers the psalms (and a few other
    chapters) after the Vulgate ("Psalm 22" there is the King James's 23): it sits in the King James's place, each verse
    with the number it prints, and a search that names it ("psalm 22 douay") is read in the Douay numbering. A chapter
    the file could not line up with certainty has no Douay.

Standard library only; fetches nothing.
"""
import json
import os
import re
import sqlite3
import threading
import zlib

MAX_VERSES = 31               # Genesis 1 and Psalm 23 whole; a longer passage is shown from its start
MAX_Q = 80

# ------------------------------------------------------------------------------------------------------ the Bible
# (eBible code, name, other names). Index + 1 is the book number in the file. `safe` books (below) may be asked for by
# chapter alone.
BOOKS = [
    ("GEN", "Genesis", "gen ge gn"), ("EXO", "Exodus", "exod exo ex"), ("LEV", "Leviticus", "lev lv"),
    ("NUM", "Numbers", "num nm"), ("DEU", "Deuteronomy", "deut deu dt"), ("JOS", "Joshua", "josh jos"),
    ("JDG", "Judges", "judg jdg"), ("RUT", "Ruth", "rut"), ("1SA", "1 Samuel", "1 sam 1 sm"), ("2SA", "2 Samuel", "2 sam 2 sm"),
    ("1KI", "1 Kings", "1 kgs 1 ki"), ("2KI", "2 Kings", "2 kgs 2 ki"), ("1CH", "1 Chronicles", "1 chron 1 chr 1 ch"),
    ("2CH", "2 Chronicles", "2 chron 2 chr 2 ch"), ("EZR", "Ezra", "ezr"), ("NEH", "Nehemiah", "neh"), ("EST", "Esther", "esth"),
    ("JOB", "Job", ""), ("PSA", "Psalms", "psalm ps psa pss"), ("PRO", "Proverbs", "prov pro prv"),
    ("ECC", "Ecclesiastes", "eccl ecc eccles qoheleth"), ("SOL", "Song of Solomon", "song of songs|song|canticles|sos"),
    ("ISA", "Isaiah", "isa"), ("JER", "Jeremiah", "jer"), ("LAM", "Lamentations", "lam"), ("EZE", "Ezekiel", "ezek eze"),
    ("DAN", "Daniel", "dan"), ("HOS", "Hosea", "hos"), ("JOE", "Joel", ""), ("AMO", "Amos", ""), ("OBA", "Obadiah", "obad"),
    ("JON", "Jonah", ""), ("MIC", "Micah", "mic"), ("NAH", "Nahum", "nah"), ("HAB", "Habakkuk", "hab"), ("ZEP", "Zephaniah", "zeph zep"),
    ("HAG", "Haggai", "hag"), ("ZEC", "Zechariah", "zech zec"), ("MAL", "Malachi", "mal"),
    ("MAT", "Matthew", "matt mt"), ("MAR", "Mark", "mk"), ("LUK", "Luke", "lk"), ("JOH", "John", "jn"), ("ACT", "Acts", "acts of the apostles"),
    ("ROM", "Romans", "rom"), ("1CO", "1 Corinthians", "1 cor"), ("2CO", "2 Corinthians", "2 cor"), ("GAL", "Galatians", "gal"),
    ("EPH", "Ephesians", "eph"), ("PHI", "Philippians", "phil php"), ("COL", "Colossians", "col"), ("1TH", "1 Thessalonians", "1 thess 1 thes"),
    ("2TH", "2 Thessalonians", "2 thess 2 thes"), ("1TI", "1 Timothy", "1 tim"), ("2TI", "2 Timothy", "2 tim"), ("TIT", "Titus", ""),
    ("PHM", "Philemon", "philem phlm"), ("HEB", "Hebrews", "heb"), ("JAM", "James", "jas"), ("1PE", "1 Peter", "1 pet 1 pt"),
    ("2PE", "2 Peter", "2 pet 2 pt"), ("1JO", "1 John", "1 jn"), ("2JO", "2 John", "2 jn"), ("3JO", "3 John", "3 jn"), ("JUD", "Jude", ""),
    ("REV", "Revelation", "revelations|rev|apocalypse"),
]
OT_BOOKS = 39
TORAH_BOOKS = 5
# asked for by chapter alone ("psalm 23", "isaiah 53", "1 corinthians 13"): names that are nothing else. Not Job, Numbers,
# Acts, Mark, John, Luke, Matthew, James, Judges, Ruth, Daniel, Joel, Amos, Jonah, Titus ... (a man, a word, a film).
SAFE_CHAPTER = frozenset("GEN EXO LEV DEU 1SA 2SA 1KI 2KI 1CH 2CH PSA PRO ECC SOL ISA JER LAM EZE HOS OBA HAB ZEP HAG ZEC MAL "
                         "ROM 1CO 2CO GAL EPH PHI COL 1TH 2TH 1TI 2TI HEB 1PE 2PE 1JO REV".split())
ONE_CHAPTER = frozenset("OBA PHM 2JO 3JO JUD".split())        # "jude 3" is verse 3
# the books by their Hebrew names: the search is then read in the Hebrew numbering
HEBREW_NAMES = {
    "GEN": "bereshit bereishit bereshith breishit", "EXO": "shemot shmot shemoth", "LEV": "vayikra", "NUM": "bamidbar bemidbar",
    "DEU": "devarim dvarim", "JOS": "yehoshua", "JDG": "shoftim", "1SA": "1 shmuel|shmuel 1|shmuel alef", "2SA": "2 shmuel|shmuel 2|shmuel bet",
    "1KI": "1 melachim|melachim 1|melachim alef", "2KI": "2 melachim|melachim 2|melachim bet", "ISA": "yeshayahu yeshayah",
    "JER": "yirmiyahu yirmeyahu", "EZE": "yechezkel", "PSA": "tehillim tehilim", "PRO": "mishlei mishle", "JOB": "iyov",
    "SOL": "shir hashirim", "RUT": "rut megillat ruth", "LAM": "eicha eichah", "ECC": "kohelet koheles", "EST": "megillat esther",
}

_ORD = {"1": "1", "i": "1", "first": "1", "1st": "1", "2": "2", "ii": "2", "second": "2", "2nd": "2", "3": "3", "iii": "3", "third": "3", "3rd": "3"}


def _names(spec: str) -> list[str]:
    """"a b|two words|c" -> names: with a "|" the pieces are whole names, without one each word is a name, and a
    leading digit binds to the word after it ("1 sam 1 sm" -> "1 sam", "1 sm")."""
    if not spec:
        return []
    if "|" in spec:
        return [s.strip() for s in spec.split("|") if s.strip()]
    out, words, i = [], spec.split(), 0
    while i < len(words):
        if words[i] in ("1", "2", "3") and i + 1 < len(words):
            out.append(words[i] + " " + words[i + 1])
            i += 2
        else:
            out.append(words[i])
            i += 1
    return out


def _book_table() -> tuple[dict, dict, set]:
    names, hebrew, full = {}, {}, set()
    for i, (code, name, other) in enumerate(BOOKS):
        full.add(name.lower())
        for n in [name.lower()] + _names(other):
            names[n] = i + 1
            if n[0] in "123" and n[1] == " ":                      # "1john", "1jn"
                names[n[0] + n[2:]] = i + 1
        for n in _names(HEBREW_NAMES.get(code, "")):
            hebrew[n] = i + 1
    return names, hebrew, full | {"psalm", "song of songs"}


# FULL_NAMES: a chapter alone is asked for only by the book's whole name. "ps 5", "gen 5", "pro 7", "song 2", "rev 2" are
# a console, a product generation, a tablet, a track and a revision; an abbreviation needs a verse ("ps 5:3").
BOOK_NAMES, HEBREW_BOOK_NAMES, FULL_NAMES = _book_table()
_BOOK_BY_CODE = {b[0]: i + 1 for i, b in enumerate(BOOKS)}

# ------------------------------------------------------------------------------------------------------ the Quran
SURAHS = ("Al-Fatihah Al-Baqarah Ali-'Imran An-Nisa Al-Ma'idah Al-An'am Al-A'raf Al-Anfal At-Tawbah Yunus Hud Yusuf Ar-Ra'd Ibrahim "
          "Al-Hijr An-Nahl Al-Isra Al-Kahf Maryam Taha Al-Anbya Al-Hajj Al-Mu'minun An-Nur Al-Furqan Ash-Shu'ara An-Naml Al-Qasas "
          "Al-'Ankabut Ar-Rum Luqman As-Sajdah Al-Ahzab Saba Fatir Ya-Sin As-Saffat Sad Az-Zumar Ghafir Fussilat Ash-Shuraa "
          "Az-Zukhruf Ad-Dukhan Al-Jathiyah Al-Ahqaf Muhammad Al-Fath Al-Hujurat Qaf Adh-Dhariyat At-Tur An-Najm Al-Qamar "
          "Ar-Rahman Al-Waqi'ah Al-Hadid Al-Mujadila Al-Hashr Al-Mumtahanah As-Saf Al-Jumu'ah Al-Munafiqun At-Taghabun At-Talaq "
          "At-Tahrim Al-Mulk Al-Qalam Al-Haqqah Al-Ma'arij Nuh Al-Jinn Al-Muzzammil Al-Muddaththir Al-Qiyamah Al-Insan "
          "Al-Mursalat An-Naba An-Nazi'at 'Abasa At-Takwir Al-Infitar Al-Mutaffifin Al-Inshiqaq Al-Buruj At-Tariq Al-A'la "
          "Al-Ghashiyah Al-Fajr Al-Balad Ash-Shams Al-Layl Ad-Duhaa Ash-Sharh At-Tin Al-'Alaq Al-Qadr Al-Bayyinah Az-Zalzalah "
          "Al-'Adiyat Al-Qari'ah At-Takathur Al-'Asr Al-Humazah Al-Fil Quraysh Al-Ma'un Al-Kawthar Al-Kafirun An-Nasr Al-Masad "
          "Al-Ikhlas Al-Falaq An-Nas").split()
assert len(SURAHS) == 114
_ARTICLES = frozenset("al an ar as ash at ad adh az".split())
# a few other spellings people type, after surah_key()
SURAH_OTHER = {"imran": 3, "alimran": 3, "aleimran": 3, "tauba": 9, "tawba": 9, "baniisrail": 17, "anbiya": 21, "yasin": 36, "shura": 42,
               "dahr": 76, "inshira": 94, "zilzal": 99, "laha": 111, "tabat": 111, "tawhid": 112, "duha": 93, "mumin": 40, "hamimsajda": 41}
# passages known by a name
QURAN_NAMED = {"ayat al kursi": (2, 255, 255), "ayatul kursi": (2, 255, 255), "ayat ul kursi": (2, 255, 255),
               "ayat al-kursi": (2, 255, 255), "the throne verse": (2, 255, 255), "throne verse": (2, 255, 255)}


def surah_key(name: str) -> str:
    """One spelling for the many ways a surah's name is written: "Al-Baqarah", "al baqara", "baqarah" -> "baqara"."""
    words = [w for w in re.split(r"[\s\-]+", re.sub(r"['’`ʿʾ]", "", name.lower())) if w]
    if len(words) > 1 and words[0] in _ARTICLES:
        words = words[1:]
    k = "".join(words)
    k = k.replace("aa", "a").replace("ee", "i").replace("oo", "u").replace("ou", "u")
    return k[:-1] if k.endswith("h") and len(k) > 3 else k


_SURAH_BY_KEY = {surah_key(n): i + 1 for i, n in enumerate(SURAHS)}
_SURAH_BY_KEY.update(SURAH_OTHER)

# ------------------------------------------------------------------------------------------------------ versions
# the words that name a version in a search, per work -> version id in the file
VERSION_WORDS = {
    "bible": {"kjv": "kjv", "king james": "kjv", "king james version": "kjv", "authorized version": "kjv", "web": "web",
              "world english bible": "web", "asv": "asv", "american standard version": "asv", "bsb": "bsb", "berean": "bsb",
              "berean standard bible": "bsb", "ylt": "ylt", "youngs literal": "ylt", "young's literal": "ylt", "jps": "jps",
              "jps 1917": "jps", "hebrew": "wlc", "in hebrew": "wlc", "wlc": "wlc", "greek": "byz", "in greek": "byz",
              "douay": "dra", "douay rheims": "dra", "douay-rheims": "dra", "douay rheims bible": "dra", "douay-rheims bible": "dra",
              "douay bible": "dra", "dra": "dra", "drb": "dra"},
    "quran": {"arabic": "ar", "in arabic": "ar", "english": "itani", "in english": "itani", "clear quran": "itani", "itani": "itani"},
    "gita": {"sanskrit": "sa", "in sanskrit": "sa", "english": "besant", "in english": "besant", "besant": "besant"},
    "dhp": {"pali": "pli", "in pali": "pli", "english": "sujato", "sujato": "sujato"},
    "baltimore": {},
}
HEBREW_VERSIONS = frozenset(("jps", "wlc"))              # naming one reads the search in the Hebrew numbering
DOUAY = "dra"                                            # naming it reads the search in the Douay numbering
_SAYS_BIBLE = ("bible verse", "bible", "scripture", "verse")
_SAYS_HEBREW = ("tanakh", "tanach", "torah", "hebrew bible")

_SPACE = re.compile(r"\s+")
_RANGE = r"(\d{1,3})(?:\s*[:.]\s*(\d{1,3})(?:\s*[-–—]\s*(\d{1,3}))?)?"
_REF_END = re.compile(r"^(.*?)\s*\b" + _RANGE + r"$")
_WORDY = re.compile(r"^(.*?)\s*\b(?:chapter|ch)\.? (\d{1,3})(?:,? (?:verses?|v|vv)\.? (\d{1,3})(?:\s*(?:[-–—]|to)\s*(\d{1,3}))?)?$")


def _clean(q: str) -> str:
    q = _SPACE.sub(" ", (q or "").strip().lower().replace("’", "'"))
    return q.rstrip("?.! ").strip()


def _strip_version(q: str, work: str) -> tuple[str, str | None]:
    """A version named at the end ("john 3:16 kjv") or the start ("kjv john 3:16"); longest name first."""
    for word in sorted(VERSION_WORDS.get(work, {}), key=len, reverse=True):
        if q.endswith(" " + word):
            return q[: -len(word) - 1].strip(), VERSION_WORDS[work][word]
        if q.startswith(word + " "):
            return q[len(word) + 1:].strip(), VERSION_WORDS[work][word]
    return q, None


def _strip_words(q: str, words) -> tuple[str, str | None]:
    """A word that says what the search is about, at either end: (the rest, the word or None)."""
    for w in words:
        if q.startswith(w + " "):
            return q[len(w) + 1:].strip(), w
        if q.endswith(" " + w):
            return q[: -len(w) - 1].strip(), w
    return q, None


def _numbers(q: str):
    """"<name> 3:16-18" / "<name> 3" / "<name> chapter 3 verse 16" -> (name, chapter, first, last) with None for what was
    not given, or None."""
    m = _WORDY.match(q)
    wordy = bool(m)
    if not m:
        m = _REF_END.match(q)
    if not m:
        return None
    name, c, a, b = m.group(1).strip(" ,"), int(m.group(2)), m.group(3), m.group(4)
    a, b = (int(a) if a else None), (int(b) if b else None)
    if c < 1 or (a is not None and a < 1) or (b is not None and b < a):
        return None
    return name, c, a, b, wordy


def _book(name: str) -> tuple[int, bool, bool] | None:
    """(book number, by its Hebrew name, by its whole name) for a book's name: "1 john", "first john", "i john", "1john",
    "song of solomon"."""
    name = name.replace(".", "").strip()
    name = re.sub(r"^the (book|gospel|epistle|letter) (of|according to|to the) ", "", name)
    name = re.sub(r"^(book|gospel|epistle) of ", "", name)
    w = name.split(" ", 1)
    if len(w) == 2 and w[0] in _ORD:
        name = _ORD[w[0]] + " " + w[1]
    if name in BOOK_NAMES:
        return BOOK_NAMES[name], False, name in FULL_NAMES
    if name in HEBREW_BOOK_NAMES:
        return HEBREW_BOOK_NAMES[name], True, True
    return None


def _parse_bible(q: str):
    q, version = _strip_version(q, "bible")
    q, says_hebrew = _strip_words(q, _SAYS_HEBREW)
    q, says = _strip_words(q, _SAYS_BIBLE)
    if not version:                                              # "bible john 3:16 kjv" either way round
        q, version = _strip_version(q, "bible")
    got = _numbers(q)
    if not got:
        return None
    name, c, a, b, wordy = got
    hit = _book(name)
    if not hit:
        return None
    book, by_hebrew, whole_name = hit
    code = BOOKS[book - 1][0]
    if code in ONE_CHAPTER and a is None and not wordy:          # "jude 3": the verse of a one-chapter book
        c, a = 1, c
    if a is None and not ((code in SAFE_CHAPTER and whole_name) or by_hebrew or says or says_hebrew or version or wordy):
        return None                                              # "mark 1", "job 3", "numbers 5", "ps 5": not asked for as scripture
    if version == DOUAY and code in ("1KI", "2KI"):               # the Douay's 1 and 2 Kings are the King James's 1 and 2 Samuel: no card for either
        return None
    hebrew = bool(by_hebrew or says_hebrew or version in HEBREW_VERSIONS)
    if hebrew and book > OT_BOOKS:
        if by_hebrew or says_hebrew:
            return None
        hebrew = False
    if says_hebrew == "torah" and book > TORAH_BOOKS:           # the Torah is the five books
        return None
    return {"work": "bible", "book": book, "chapter": c, "first": a, "last": b if b is not None else a, "version": version,
            "hebrew": hebrew, "douay": version == DOUAY and not hebrew}


def _parse_quran(q: str):
    if q in QURAN_NAMED:
        s, a, b = QURAN_NAMED[q]
        return {"work": "quran", "book": 0, "chapter": s, "first": a, "last": b, "version": None}
    q, version = _strip_version(q, "quran")
    m = re.match(r"^(?:the )?(?:holy )?(?:quran|qur'an|koran|qur an)(?: (?:surah|sura|surat|chapter))? (.+)$", q)
    named = re.match(r"^(?:surah|sura|surat|suratul|surah no|surah number) (.+)$", q) if not m else None
    rest = (m or named).group(1).strip() if (m or named) else None
    if rest is None:
        return None
    if not version:
        rest, version = _strip_version(rest, "quran")
    # "2:255", "2 255", "2 verse 255", "2 ayah 255-257", "2", "al-baqarah 255", "al-baqarah", "yasin 1-5"
    m2 = re.match(r"^(.+?)(?:\s*[:.]\s*|,? (?:ayah|ayat|aya|verses?|v)\.? | )(\d{1,3})(?:\s*(?:[-–—]|to)\s*(\d{1,3}))?$", rest)
    if m2:
        head, a, b = m2.group(1).strip(), int(m2.group(2)), m2.group(3)
    else:
        head, a, b = rest, None, None
    if head.isdigit():
        s = int(head)
    else:
        s = _SURAH_BY_KEY.get(surah_key(head))
        if s is None and m2 and not re.search(r"[:.]|ayah|ayat|aya|verse", rest):      # "surah ya sin": the number was not a verse
            return None
    if s is None or not 1 <= s <= 114 or (a is not None and a < 1):
        return None
    b = int(b) if b else a
    if b is not None and b < a:
        return None
    return {"work": "quran", "book": 0, "chapter": s, "first": a, "last": b, "version": version}


def _parse_gita(q: str):
    """"bhagavad gita 2:47", "gita 2.47", "bhagavad gita chapter 2 verse 47", "bhagavad gita 12" (the chapter). A bare
    "gita 12" is not asked for as scripture: the chapter alone needs the full name or the word "chapter"."""
    q, version = _strip_version(q, "gita")
    m = re.match(r"^(?:the )?(bhagavad[ -]?gita|bhagavadgita|bhagwad gita|bhagavad geeta|gita|geeta)(?: as it is)? (.+)$", q)
    if not m:
        return None
    got = _numbers(m.group(1) + " " + m.group(2))
    if not got or got[0] != m.group(1):
        return None
    _name, c, a, b, wordy = got
    if not 1 <= c <= 18 or (a is None and m.group(1) in ("gita", "geeta") and not wordy and not version):
        return None
    return {"work": "gita", "book": 0, "chapter": c, "first": a, "last": b if b is not None else a, "version": version}


def _parse_flat(q: str, work: str, heads: str, item: str):
    """A work addressed by one running number: "dhammapada 183", "dhammapada verse 183-185", "baltimore catechism question 6"."""
    q, version = _strip_version(q, work)
    m = re.match(r"^(?:the )?(?:" + heads + r")(?:,? (?:" + item + r"))?\.? (\d{1,4})(?:\s*(?:[-–—]|to)\s*(\d{1,4}))?$", q)
    if not m:
        return None
    a = int(m.group(1))
    b = int(m.group(2)) if m.group(2) else a
    if a < 1 or b < a:
        return None
    return {"work": work, "book": 0, "chapter": None, "first": a, "last": b, "version": version}


def parse(q: str) -> dict | None:
    """The passage a search asks for, or None. {"work", "book", "chapter", "first", "last", "version", "hebrew"?}:
    first/last None means the whole chapter."""
    q = _clean(q)
    if not q or len(q) > MAX_Q or not re.search(r"\d", q) and not re.match(r"^(surah|sura|surat|ayat|ayatul|the throne|throne) ", q):
        return None
    return (_parse_quran(q) or _parse_gita(q) or _parse_flat(q, "dhp", "dhammapada|dhp", "verses?|v")
            or _parse_flat(q, "baltimore", "baltimore catechism", "question|q|no|number|lesson question")
            or _parse_bible(q))


# ------------------------------------------------------------------------------------------------------ the file
APP_ID = 0x4C535054            # "LSPT"
FORMAT = 1


class Store:
    """scripture.sqlite, read-only, one connection per thread.

    versions(id, work, name, short, lang, dir, rank, licence, credit, url)
    chapters(version, book, chapter, first, last, data)   data = zlib(JSON [[n, text] | [n, text, label], ...])
    hebmap(book, hchapter, hverse, chapter, verse)        the Hebrew numbering -> the English, where they differ
    vermap(version, book, vchapter, vverse, chapter, verse)  another version's own numbering -> the English (Greek, from data version 2)
    """

    def __init__(self, path: str):
        self.path = path
        self._local = threading.local()
        db = self.db
        if db.execute("PRAGMA application_id").fetchone()[0] != APP_ID or db.execute("PRAGMA user_version").fetchone()[0] != FORMAT:
            raise RuntimeError(f"{path}: not a scripture file of format {FORMAT}")
        left = db.execute("SELECT value FROM meta WHERE key = 'hebrew_left_out'").fetchone()
        self.hebrew_left_out = frozenset(tuple(x) for x in json.loads(left[0])) if left else frozenset()
        # data version 2 (vermap, dra_left_out): a file of data version 1 has neither, and answers as before
        self._vermap = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'vermap'").fetchone() is not None
        dleft = db.execute("SELECT value FROM meta WHERE key = 'dra_left_out'").fetchone()
        self.dra_left_out = frozenset(tuple(x) for x in json.loads(dleft[0])) if dleft else frozenset()
        self._versions: dict = {}
        for row in db.execute("SELECT id, work, name, short, lang, dir, licence, credit, url FROM versions ORDER BY work, rank"):
            self._versions.setdefault(row[1], []).append(dict(zip(("id", "work", "name", "short", "lang", "dir", "licence", "credit", "url"), row)))

    @property
    def db(self) -> sqlite3.Connection:
        c = getattr(self._local, "db", None)
        if c is None:
            c = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False)
            self._local.db = c
        return c

    def versions(self, work: str) -> list[dict]:
        return self._versions.get(work, [])

    @staticmethod
    def _rows(blob) -> list:
        return json.loads(zlib.decompress(blob))

    def chapter(self, version: str, book: int, chapter: int) -> list:
        r = self.db.execute("SELECT data FROM chapters WHERE version = ? AND book = ? AND chapter = ?", (version, book, chapter)).fetchone()
        return self._rows(r[0]) if r else []

    def span(self, version: str, book: int, first: int, last: int) -> list:
        """A work with one running number: the rows of first..last, whichever chapters hold them."""
        out = []
        for (blob,) in self.db.execute("SELECT data FROM chapters WHERE version = ? AND book = ? AND last >= ? AND first <= ? ORDER BY first",
                                       (version, book, first, last)):
            out += [r for r in self._rows(blob) if first <= r[0] <= last]
        return out

    def chapter_name(self, work: str, book: int, n: int) -> str | None:
        """The chapter a running number falls in ("Dhammapada 183" is in "The Buddhas")."""
        r = self.db.execute("SELECT name FROM names WHERE work = ? AND book = ? AND first <= ? AND last >= ?", (work, book, n, n)).fetchone()
        return r[0] if r else None

    def from_hebrew(self, book: int, chapter: int, verse: int) -> tuple[int, int]:
        r = self.db.execute("SELECT chapter, verse FROM hebmap WHERE book = ? AND hchapter = ? AND hverse = ?", (book, chapter, verse)).fetchone()
        return (r[0], r[1]) if r else (chapter, verse)

    def from_douay(self, book: int, chapter: int, verse: int) -> tuple[int, int]:
        """A Douay-Rheims chapter and verse -> the King James's (where the file lined the Douay up: the same when they agree)."""
        if not self._vermap:
            return (chapter, verse)
        r = self.db.execute("SELECT chapter, verse FROM vermap WHERE version = 'dra' AND book = ? AND vchapter = ? AND vverse = ?",
                            (book, chapter, verse)).fetchone()
        return (r[0], r[1]) if r else (chapter, verse)

    def to_hebrew_first(self, book: int, chapter: int) -> bool:
        """Does the Hebrew text number this English chapter differently anywhere?"""
        return self.db.execute("SELECT 1 FROM hebmap WHERE book = ? AND chapter = ? LIMIT 1", (book, chapter)).fetchone() is not None


def open_store(path: str) -> Store | None:
    return Store(path) if path and os.path.isfile(path) else None


# ------------------------------------------------------------------------------------------------------ the card
WORK_NAME = {"bible": "Bible", "quran": "Quran", "gita": "Bhagavad Gita", "dhp": "Dhammapada", "baltimore": "Baltimore Catechism"}
DEFAULT_VERSION = {"bible": "kjv", "quran": "itani", "gita": "besant", "dhp": "sujato", "baltimore": "bc2"}


def _range_text(a: int, b: int) -> str:
    return str(a) if a == b else f"{a}–{b}"


def _title(p: dict, first, last, whole: bool, store: Store) -> tuple[str, str]:
    """(title, subtitle) in the numbers the search used."""
    work = p["work"]
    if work == "bible":
        name = BOOKS[p["book"] - 1][1]
        if name == "Psalms":
            name = "Psalm"
        one = BOOKS[p["book"] - 1][0] in ONE_CHAPTER
        head = name if one and not whole else f"{name} {p['chapter']}"
        if whole:
            return head, ""
        return (f"{head} {_range_text(first, last)}" if one else f"{head}:{_range_text(first, last)}"), ""
    if work == "quran":
        head = f"Quran {p['chapter']}" if whole else f"Quran {p['chapter']}:{_range_text(first, last)}"
        return head, "Surah " + SURAHS[p["chapter"] - 1]
    if work == "gita":
        return (f"Bhagavad Gita, chapter {p['chapter']}" if whole else f"Bhagavad Gita {p['chapter']}:{_range_text(first, last)}"), ""
    if work == "dhp":
        return f"Dhammapada {_range_text(first, last)}", store.chapter_name("dhp", 0, first) or ""
    return f"Baltimore Catechism, question{'s' if last != first else ''} {_range_text(first, last)}", store.chapter_name(work, 0, first) or ""


def answer(q: str, store: Store | None) -> dict | None:
    """The card for a search that asks for a passage the file holds, else None.

    {"kind": "scripture", "work", "title", "subtitle", "default": version id, "numbering"?: "hebrew",
     "versions": [{"id", "name", "short", "lang", "dir", "credit", "url", "verses": [{"n": "16", "text": "..."}]}],
     "more"?: {"shown": 31, "of": 176}}
    """
    if store is None:
        return None
    p = parse(q)
    if not p:
        return None
    work, book = p["work"], p["book"]
    versions = store.versions(work)
    if not versions:
        return None
    chapter, first, last = p["chapter"], p["first"], p["last"]
    whole = first is None
    typed = (first, last)
    if p.get("hebrew") and (book, chapter) in store.hebrew_left_out:
        return None                                              # a chapter whose Hebrew numbering the file could not line up
    if p.get("hebrew") and not whole:                            # the Hebrew numbering -> the English chapter and verse
        c1, first = store.from_hebrew(book, chapter, first)
        c2, last = store.from_hebrew(book, chapter, last)
        if c2 != c1:                                             # a passage across the English chapter break: to its end
            last = 999
        chapter = c1
    douay = bool(p.get("douay"))
    moved = False
    if douay:                                                    # the Douay-Rheims numbering -> the English chapter and verse
        if (book, chapter) in store.dra_left_out:
            return None                                          # a chapter whose Douay verses the file could not line up
        c1, _v = store.from_douay(book, chapter, 1 if whole else first)
        if whole:
            moved = c1 != chapter
        else:
            c1, first = store.from_douay(book, chapter, first)
            c2, last = store.from_douay(book, chapter, last)
            if c2 != c1:
                last = 999
            moved = (c1, first) != (chapter, typed[0])
        chapter = c1
    flat = chapter is None
    got = []
    for v in versions:
        rows = store.span(v["id"], book, first, last) if flat else store.chapter(v["id"], book, chapter)
        if rows:
            got.append((v, rows))
    if not got:
        return None
    held = [r[0] for _v, rows in got for r in rows]              # the numbers the file holds, of this chapter or span
    if whole:
        first, last = min(held), max(held)
    last = min(last, max(held))                                  # "john 3:16-99" ends where the chapter does
    if last < first:
        return None
    of = None
    if last - first + 1 > MAX_VERSES:
        of = last - first + 1
        last = first + MAX_VERSES - 1
    out = []
    for v, rows in got:
        verses = [{"n": str(r[2]) if len(r) > 2 and r[2] else str(r[0]), "text": r[1]} for r in rows if first <= r[0] <= last and r[1]]
        if verses:
            out.append({"id": v["id"], "name": v["name"], "short": v["short"], "lang": v["lang"], "dir": v["dir"],
                        "credit": v["credit"], "url": v["url"], "verses": verses})
    if not out:
        return None
    ids = [v["id"] for v in out]
    default = p["version"] if p["version"] in ids else None
    if default is None and p["version"]:
        return None                                              # the version asked for does not hold this passage
    if default is None and p.get("hebrew"):
        default = next((i for i in ("jps", "wlc") if i in ids), None)
    if default is None:
        default = DEFAULT_VERSION[work] if DEFAULT_VERSION[work] in ids else ids[0]
    if p.get("hebrew"):                                          # the Hebrew versions lead the list
        out.sort(key=lambda v: v["id"] not in HEBREW_VERSIONS)
    shown_last = min(last, max(int(_n) for _n in [first] + [r[0] for _v, rows in got for r in rows if first <= r[0] <= last]))
    if (p.get("hebrew") or douay) and not whole:
        t_first, t_last = typed
    else:
        t_first, t_last = first, shown_last
    title, subtitle = _title(p, t_first, t_last, whole and of is None, store)
    card = {"kind": "scripture", "work": work, "work_name": WORK_NAME[work], "title": title, "subtitle": subtitle,
            "default": default, "versions": out}
    if p.get("hebrew"):
        card["numbering"] = "hebrew"
    elif douay and (moved or any(len(r) > 2 and r[2] for _v, rows in got if _v["id"] == DOUAY for r in rows if first <= r[0] <= last)):
        card["numbering"] = "douay"                              # the numbers typed are the Douay's, and the other versions print theirs
    elif work == "bible" and ((book <= OT_BOOKS and store.to_hebrew_first(book, chapter))
                              or any(len(r) > 2 and r[2] for _v, rows in got for r in rows if first <= r[0] <= last)):
        card["numbering"] = "english"                            # a version (Hebrew, Greek ...) prints its own verse numbers here
    if of is not None:
        card["more"] = {"shown": MAX_VERSES, "of": of}
    return card
