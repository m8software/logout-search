#!/usr/bin/env python3
"""Build scripture.sqlite: the passages the scripture card shows (serve/api/scripture.py, SEARCH_SCRIPTURE).

    build_scripture.py fetch --src DIR             download the sources into DIR (one folder per source), nothing else
    build_scripture.py build --src DIR --out FILE  read DIR, write FILE, print what it holds as JSON

Only texts whose licence was read at its source go in (2026-12-07); each is listed in SOURCES with that licence and in
apps/search/THIRD-PARTY-LICENSES.md. Two rules follow from the licences:
  - the Tanzil Arabic text may be copied only verbatim: it is stored byte for byte as downloaded, and its notice is
    kept in the file (meta "notice:ar");
  - the Clear Quran's wording may not be changed: stored as downloaded.
The public-domain texts are cleaned of print marks only (the paragraph sign; the square brackets the King James, the
American Standard and Young's put round supplied words; eBible's inline Hebrew verse numbers in the JPS 1917 text).

Numbering. The Bible is keyed by the English (King James) chapter and verse, which is how eBible publishes every
translation here, the JPS 1917 included. The JPS text carries the Hebrew number of each verse inline, "(51-3)", wherever
the two differ. Those marks are the map: each verse of the Hebrew text (WLC, published in its own numbering) is filed
under the English verse that holds its mark, every verse carries the number its own version prints, and `hebmap` turns
a Hebrew reference into the English one. build fails unless every Hebrew verse is placed exactly once.
The Greek text numbers a few chapters its own way (John 1 splits verse 38); a chapter whose verse numbers are not the
King James's is left out of the Greek, so the card never shows a neighbouring verse as the one asked for.

Standard library only. The sources are untrusted downloads: they are parsed as text, nothing in them is run.
"""
import argparse
import collections
import html
import json
import os
import re
import sqlite3
import sys
import urllib.request
import zipfile
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "serve", "api"))
import scripture as sc  # noqa: E402

UA = "Mozilla/5.0 (build_scripture)"
EBIBLE = "https://ebible.org/Scriptures/{id}_vpl.zip"
BILARA = "https://raw.githubusercontent.com/suttacentral/bilara-data/published/"
PD = "Public domain"

# id -> what it is. `source` is the folder under --src; `files` are (name, url) to fetch.
SOURCES = collections.OrderedDict([
    ("kjv", {"work": "bible", "name": "King James Version", "short": "KJV", "lang": "en", "licence": PD, "credit": "Public domain",
             "url": "https://ebible.org/find/details.php?id=eng-kjv2006", "ebible": "eng-kjv2006", "unbracket": True}),
    ("bsb", {"work": "bible", "name": "Berean Standard Bible", "short": "BSB", "lang": "en", "licence": PD, "credit": "Public domain",
             "url": "https://ebible.org/find/details.php?id=engbsb", "ebible": "engbsb"}),
    ("web", {"work": "bible", "name": "World English Bible", "short": "WEB", "lang": "en", "licence": PD, "credit": "Public domain",
             "url": "https://ebible.org/find/details.php?id=eng-web", "ebible": "eng-web"}),
    ("asv", {"work": "bible", "name": "American Standard Version (1901)", "short": "ASV", "lang": "en", "licence": PD,
             "credit": "Public domain", "url": "https://ebible.org/find/details.php?id=eng-asv", "ebible": "eng-asv", "unbracket": True}),
    ("ylt", {"work": "bible", "name": "Young's Literal Translation", "short": "YLT", "lang": "en", "licence": PD, "credit": "Public domain",
             "url": "https://ebible.org/find/details.php?id=engylt", "ebible": "engylt", "unbracket": True}),
    ("jps", {"work": "bible", "name": "JPS Tanakh (1917)", "short": "JPS 1917", "lang": "en", "licence": PD, "credit": "Public domain",
             "url": "https://ebible.org/find/details.php?id=engjps", "ebible": "engjps", "hebrew_numbers": True}),
    ("wlc", {"work": "bible", "name": "Hebrew (Westminster Leningrad Codex)", "short": "Hebrew", "lang": "he", "dir": "rtl", "licence": PD,
             "credit": "Public domain", "url": "https://ebible.org/find/details.php?id=hboWLC", "ebible": "hboWLC", "hebrew_text": True}),
    ("byz", {"work": "bible", "name": "Greek (Byzantine text)", "short": "Greek", "lang": "grc", "licence": PD, "credit": "Public domain",
             "url": "https://ebible.org/find/details.php?id=grcbyz", "ebible": "grcbyz", "own_numbers": True}),
    ("itani", {"work": "quran", "name": "Clear Quran (Talal Itani)", "short": "Clear Quran", "lang": "en",
               "licence": "CC BY-ND 4.0 with the translator's added permissions (commercial use, reformatting); wording unchanged",
               "credit": "Translation by Talal Itani, ClearQuran.com", "url": "https://clearquran.com",
               "files": [("clearquran-god.zip", "https://d.clearquran.com/text/clearquran-txt-god-edition.zip")]}),
    # Pickthall (1930) is public domain, but the only verse-per-line copy found (fawazahmed0/quran-api) names tanzil.net
    # as its source, and tanzil.net offers its translations "for non-commercial purposes only": left out until a copy
    # with a clean origin is found or the owner decides (2026-12-08).
    ("ar", {"work": "quran", "name": "Arabic (Uthmani)", "short": "Arabic", "lang": "ar", "dir": "rtl",
            "licence": "CC BY 3.0, verbatim copies only (Tanzil Project)", "credit": "Tanzil Quran Text, Tanzil Project", "url": "https://tanzil.net",
            "files": [("tanzil-uthmani.txt", "https://tanzil.net/pub/download/index.php?quranType=uthmani&outType=txt-2&agree=true")]}),
    ("besant", {"work": "gita", "name": "Annie Besant (1905; 4th edition, 1922)", "short": "Besant", "lang": "en", "licence": PD,
                "credit": "The Bhagavad-Gita, translated by Annie Besant, via Wikisource. Public domain",
                "url": "https://en.wikisource.org/wiki/Bhagavad-Gita_(Besant_4th)", "gita": True}),
    ("sa", {"work": "gita", "name": "Sanskrit", "short": "Sanskrit", "lang": "sa", "licence": PD,
            "credit": "Sanskrit text as printed in Annie Besant's edition, via Wikisource. Public domain",
            "url": "https://en.wikisource.org/wiki/Bhagavad-Gita_(Besant_4th)"}),
    ("sujato", {"work": "dhp", "name": "Bhikkhu Sujato", "short": "Sujato", "lang": "en", "licence": "CC0-1.0",
                "credit": "Translation by Bhikkhu Sujato, SuttaCentral. CC0", "url": "https://suttacentral.net/dhp",
                "bilara": "translation/en/sujato/sutta/kn/dhp/{n}_translation-en-sujato.json"}),
    ("pli", {"work": "dhp", "name": "Pali (Mahāsaṅgīti)", "short": "Pali", "lang": "pi", "licence": PD,
             "credit": "Mahāsaṅgīti Tipiṭaka, via SuttaCentral. Public domain", "url": "https://suttacentral.net/dhp",
             "bilara": "root/pli/ms/sutta/kn/dhp/{n}_root-pli-ms.json"}),
    ("bc2", {"work": "baltimore", "name": "Baltimore Catechism No. 2 (1885)", "short": "No. 2", "lang": "en", "licence": PD,
             "credit": "A Catechism of Christian Doctrine, No. 2 (1885), Project Gutenberg. Public domain",
             "url": "https://www.gutenberg.org/ebooks/14552", "files": [("pg14552.txt", "https://www.gutenberg.org/cache/epub/14552/pg14552.txt")]}),
])
# the Dhammapada's 26 chapters as SuttaCentral files them: first-last verse
DHP_FILES = ("1-20 21-32 33-43 44-59 60-75 76-89 90-99 100-115 116-128 129-145 146-156 157-166 167-178 179-196 197-208 209-220 "
             "221-234 235-255 256-272 273-289 290-305 306-319 320-333 334-359 360-382 383-423").split()


MAX_BY_NEIGHBOUR = 10
MAX_LEFT_OUT = 3              # chapters of the Hebrew text left out (one, 2026-12-07: Psalm 70)


WIKISOURCE_GITA = "https://en.wikisource.org/wiki/Bhagavad-Gita_(Besant_4th)/Discourse_{n}?action=render"
GITA_VERSES = (47, 72, 43, 42, 29, 47, 30, 28, 34, 42, 55, 20, 35, 27, 20, 24, 28, 78)   # this edition counts 35 in chapter 13
GITA_MAX_MISNUMBERED = 3      # the transcription's own slips in the English numbers ("(15)" printed after verse 14)


class BuildError(Exception):
    pass


# ---------------------------------------------------------------------------------------------------- fetch
def _get(url: str, dest: str) -> None:
    if os.path.exists(dest) and os.path.getsize(dest) > 0:
        return
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=120) as r:
        body = r.read()
    if not body:
        raise BuildError(f"{url}: empty reply")
    with open(dest + ".part", "wb") as f:
        f.write(body)
    os.replace(dest + ".part", dest)


def fetch(src: str) -> None:
    for vid, s in SOURCES.items():
        d = os.path.join(src, vid)
        os.makedirs(d, exist_ok=True)
        if "ebible" in s:
            _get(EBIBLE.format(id=s["ebible"]), os.path.join(d, s["ebible"] + "_vpl.zip"))
        for name, url in s.get("files", []):
            _get(url, os.path.join(d, name))
        if s.get("gita"):
            for n in range(1, 19):
                _get(WIKISOURCE_GITA.format(n=n), os.path.join(d, f"d{n}.html"))
        if "bilara" in s:
            for r in DHP_FILES:
                path = s["bilara"].format(n="dhp" + r)
                _get(BILARA + path, os.path.join(d, os.path.basename(path)))
        print(f"fetched {vid}", file=sys.stderr)


# ---------------------------------------------------------------------------------------------------- read
_VPL = re.compile(r"^(\w{3}) (\d+):(\d+) ?(.*)$")
_HEB_MARK = re.compile(r"\((\d+)-(\d+)\)\s*")


def _zip_text(path: str, suffix: str) -> str:
    with zipfile.ZipFile(path) as z:
        names = [n for n in z.namelist() if n.endswith(suffix)]
        if len(names) != 1:
            raise BuildError(f"{path}: {len(names)} files ending {suffix}")
        return z.read(names[0]).decode("utf-8-sig")


def read_vpl(src: str, vid: str) -> dict:
    """{(book number, chapter, verse): text} for the 66 books, as eBible publishes it."""
    s = SOURCES[vid]
    out = {}
    for line in _zip_text(os.path.join(src, vid, s["ebible"] + "_vpl.zip"), "_vpl.txt").splitlines():
        m = _VPL.match(line)
        if not m:
            if line.strip():
                raise BuildError(f"{vid}: unreadable line {line[:60]!r}")
            continue
        book = sc._BOOK_BY_CODE.get(m.group(1))
        if book is None:                         # the books outside the 66 (the World English Bible carries them)
            continue
        out[(book, int(m.group(2)), int(m.group(3)))] = m.group(4)
    if len(out) < 7000:
        raise BuildError(f"{vid}: only {len(out)} verses")
    return out


def clean_pd(text: str, unbracket: bool) -> str:
    text = text.replace("¶", " ")
    if unbracket:
        text = text.replace("[", "").replace("]", "")
    return re.sub(r"\s+", " ", text).strip()


def read_pipe(text: str, verbatim: bool) -> dict:
    """"surah|ayah|text" lines -> {(0, surah, ayah): text}; lines starting # and blank lines are not verses."""
    out = {}
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        a = line.split("|", 2)
        if len(a) != 3 or not a[0].isdigit() or not a[1].isdigit():
            raise BuildError(f"unreadable line {line[:60]!r}")
        out[(0, int(a[0]), int(a[1]))] = a[2] if verbatim else a[2].strip()
    if len(out) != 6236:
        raise BuildError(f"{len(out)} verses, the Quran has 6236")
    return out


def read_bilara(src: str, vid: str, only: set | None = None) -> tuple[dict, dict, set]:
    """({(0, chapter index, verse): lines joined by newline}, {chapter index: its heading}, the line keys used) from
    SuttaCentral's files. `only`: the line keys to keep. The Pali file ends chapters and the book with scribal notes
    ("Yamakavaggo paṭhamo.", the closing summary) that the translation leaves empty; the Pali is cut to the lines the
    translation has, so both versions hold the same verse."""
    s = SOURCES[vid]
    out, heads, used = {}, {}, set()
    for i, r in enumerate(DHP_FILES, 1):
        with open(os.path.join(src, vid, os.path.basename(s["bilara"].format(n="dhp" + r))), encoding="utf-8") as f:
            data = json.load(f)
        lines = collections.OrderedDict()
        for key, text in data.items():
            m = re.match(r"^dhp(\d+):(\d+)(?:\.(\d+))?$", key)
            if not m:
                raise BuildError(f"{vid}: key {key!r}")
            if m.group(2) == "0":
                if m.group(3) == "3":
                    heads[i] = re.sub(r"^\d+\.\s*", "", text.strip())
                continue
            if text.strip() and (only is None or key in only):
                lines.setdefault(int(m.group(1)), []).append(text.strip())
                used.add(key)
        first, last = (int(x) for x in r.split("-"))
        if sorted(lines) != list(range(first, last + 1)):
            raise BuildError(f"{vid}: dhp{r} holds verses {min(lines)}..{max(lines)} ({len(lines)})")
        for n, ls in lines.items():
            out[(0, i, n)] = "\n".join(ls)
    return out, heads, used


_DEVANAGARI = re.compile(r"[\u0900-\u097F]")
_SA_END = re.compile(r"॥\s*([०-९]+)\s*॥")
_DEV_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")


def read_gita(src_dir: str) -> tuple[dict, dict]:
    """Wikisource's transcription of Annie Besant's Bhagavad-Gita (each verse in Sanskrit, then in English) ->
    ({(0, chapter, verse): english}, {(0, chapter, verse): sanskrit}).

    The Sanskrit verse ends with its number ("॥ ४७ ॥"), and the English of that verse is everything up to the next
    Sanskrit line. The English number printed after it ("(47)") is not what files the verse — the transcription drops
    or mistypes a few — but it is checked: more than GITA_MAX_MISNUMBERED disagreements fails the build."""
    en, sa, wrong = {}, {}, []
    for c in range(1, 19):
        page = open(os.path.join(src_dir, f"d{c}.html"), encoding="utf-8").read()
        page = re.sub(r"<style.*?</style>|<sup.*?</sup>", "", page, flags=re.S)
        text = html.unescape(re.sub(r"<[^>]+>", "\n", page))
        lines = [ln.replace("\u200b", "").strip() for ln in text.split("\n")]
        lines = [ln for ln in lines if ln and '"template"' not in ln and not ln.startswith(("<span", '",{'))]
        start = next((i for i, ln in enumerate(lines) if re.search(r"DISCOURSE\.?$", ln)), None)
        if start is None:
            raise BuildError(f"gita: chapter {c} has no heading")
        cur, sbuf, ebuf = None, [], []

        def close():
            if cur is not None:
                body = re.sub(r"\s+([,.;:!?])", r"\1", re.sub(r"\s+", " ", " ".join(ebuf))).strip()
                if not body:
                    raise BuildError(f"gita: {c}:{cur} has no English")
                en[(0, c, cur)] = re.sub(r"^((?:[A-Z][\w'âîûÂÎÛ-]+ ){1,3}said:) ", r"\1\n", body)
        for ln in lines[start + 1:]:
            if ln.startswith("Thus in the glorious Upanishads"):
                break
            if _DEVANAGARI.search(ln):
                if not sbuf:
                    close()
                    if cur == GITA_VERSES[c - 1]:          # the chapter's Sanskrit colophon ends "॥ 18 ॥" too: not a verse
                        cur = None
                        break
                    cur, ebuf = None, []
                sbuf.append(ln)
                m = _SA_END.search(ln)
                if m:
                    cur = int(m.group(1).translate(_DEV_DIGITS))
                    sa[(0, c, cur)] = "\n".join(sbuf)
                    sbuf = []
                continue
            m = re.fullmatch(r"\((\d{1,2})\)?", ln)
            if m:
                if cur is not None and ln.endswith(")") and int(m.group(1)) != cur:
                    wrong.append((c, cur, ln))
                continue
            if cur is not None:
                ebuf.append(ln)
        close()
        want = list(range(1, GITA_VERSES[c - 1] + 1))
        for name, got in (("English", en), ("Sanskrit", sa)):
            have = sorted(k[2] for k in got if k[1] == c)
            if have != want:
                raise BuildError(f"gita: chapter {c} {name} holds {len(have)} verses, not 1..{len(want)} (missing {sorted(set(want) - set(have))[:5]})")
    if len(wrong) > GITA_MAX_MISNUMBERED:
        raise BuildError(f"gita: {len(wrong)} English verse numbers disagree with the Sanskrit's {wrong[:6]}")
    return en, sa


def read_catechism(path: str) -> tuple[dict, dict]:
    """Project Gutenberg's Baltimore Catechism No. 2 -> ({(0, lesson, question number): "Q. ...\\nA. ..."}, {lesson: its title})."""
    text = open(path, encoding="utf-8-sig").read().replace("\r\n", "\n")
    a, b = text.find("*** START OF"), text.find("*** END OF")
    if a < 0 or b < 0:
        raise BuildError("catechism: no Project Gutenberg start/end marks")
    out, heads, lesson, cur = {}, {}, 0, None
    q_re = re.compile(r"^\s*(\d+)\. Q\. (.*)$")

    def close():
        if cur:
            n, q, ans = cur
            q = re.sub(r"\s+", " ", " ".join(q)).strip()
            paras = [re.sub(r"\s+", " ", p).strip() for p in "\n".join(ans).split("\n\n")]
            ans_text = "\n".join(p for p in paras if p)
            if not q or not ans_text.startswith("A. "):
                raise BuildError(f"catechism: question {n} did not parse ({q[:40]!r} / {ans_text[:40]!r})")
            out[(0, lesson, n)] = "Q. " + q + "\n" + ans_text

    lines = text[a:b].split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        m = q_re.match(line)
        head = re.match(r"^\s*LESSON ([A-Z\-]+)\s*$", line.strip())
        if head or (cur and re.match(r"^\s*(PRAYERS|THE [A-Z ]+|[A-Z][A-Z ,\.\-']{8,})\s*$", line) and not line.strip().startswith(("A.", "Q."))):
            close()
            cur = None
            if head:
                lesson += 1
                j = i + 1
                while j < len(lines) and not lines[j].strip():
                    j += 1
                heads[lesson] = re.sub(r"\s+", " ", lines[j]).strip().title() if j < len(lines) and not q_re.match(lines[j]) else ""
        elif m:
            close()
            cur = (int(m.group(1)), [m.group(2)], [])
        elif cur:
            if cur[2] or line.lstrip().startswith("A. "):
                cur[2].append(line.strip())
            else:
                cur[1].append(line.strip())
        i += 1
    close()
    nums = sorted(k[2] for k in out)
    if nums != list(range(1, len(nums) + 1)) or len(nums) < 400:
        raise BuildError(f"catechism: questions {nums[:3]}..{nums[-3:]} ({len(nums)}) are not 1..N")
    return out, heads


# ---------------------------------------------------------------------------------------------------- the Hebrew map
def _place(claims: dict) -> tuple[dict, dict]:
    """claims (english verse -> the hebrew verses it holds) -> (english verse -> the hebrew verses filed under it, hebrew
    verse -> english verse). A Hebrew verse that spans several English ones (Exodus 20:13 holds four commandments in
    the JPS numbering, 20:13-16 in English) is filed under the first of them and the others hold none."""
    to_eng = {}
    for key in sorted(claims):
        for r in claims[key]:
            to_eng.setdefault(r, key)
    return {key: [r for r in refs if to_eng[r] == key] for key, refs in claims.items()}, to_eng


def hebrew_map(jps_raw: dict, wlc: dict, english: dict) -> tuple[dict, dict, dict, dict]:
    """The JPS text's inline Hebrew numbers are the map between the two numberings.

    -> (jps_to_heb, jps_to_eng, wlc_to_heb, report). jps_*: the map as the JPS prints it (its verse labels, and how a
    search in the Hebrew numbering is read). wlc_to_heb: english verse -> the verses of the Hebrew text filed under
    it. The Hebrew text here does not always number as the JPS does: it counts the Ten Commandments verse by verse as
    English Bibles do (Exodus 20, Deuteronomy 5), so a chapter whose verse numbers are the English chapter's and not
    the JPS's is taken as numbered in English; and a verse the JPS counts but the Hebrew text does not have is
    dropped. Every verse of the Hebrew text must end up placed, once, or the build fails."""
    claims = {}
    for key, text in jps_raw.items():
        marks = [(key[0], int(m.group(1)), int(m.group(2))) for m in _HEB_MARK.finditer(text)]
        claims[key] = marks or [key]
    jps_to_heb, jps_to_eng = _place(claims)

    def by_chapter(keys):
        out = collections.defaultdict(set)
        for (b, c, v) in keys:
            out[(b, c)].add(v)
        return out
    claimed, have, eng = by_chapter(r for refs in claims.values() for r in refs), by_chapter(wlc), by_chapter(k for k in english if k[0] <= sc.OT_BOOKS)
    as_english = sorted(ch for ch in have if have[ch] != claimed.get(ch) and have[ch] == eng.get(ch))
    wclaims = {}
    for key, refs in claims.items():
        if key[:2] in as_english:
            wclaims[key] = [key]
        else:
            wclaims[key] = [r for r in refs if r[:2] not in as_english and r in wlc]
    dropped = sum(1 for key, refs in claims.items() if key[:2] not in as_english for r in refs if r[:2] not in as_english and r not in wlc)
    wlc_to_heb, wlc_to_eng = _place(wclaims)
    # a Hebrew verse the JPS file leaves unmarked (four, 2026-12-07). Where the English verse holding the next Hebrew
    # verse does not begin with its mark, the unmarked start of that verse is it (1 Kings 22:43, Psalm 81:1); else it
    # is the tail of the verse before (1 Samuel 21:1 ends English 20:42). More than MAX_BY_NEIGHBOUR of these means
    # the source changed: fail.
    order = sorted(wlc)
    starts_marked = {key: bool(_HEB_MARK.match(text.lstrip())) for key, text in jps_raw.items()}
    by_neighbour = []
    # ... but only in a chapter the JPS file marks at all. One with no marks whose count still differs (Psalm 70: the
    # heading is verse 1 in Hebrew and the file does not say so) cannot be lined up: the Hebrew text is left out of it.
    marked = {r[:2] for key, refs in claims.items() for r in refs if r != key}
    left_out = sorted({r[:2] for r in order if r not in wlc_to_eng and r[:2] not in marked})
    if len(left_out) > MAX_LEFT_OUT:
        raise BuildError(f"Hebrew map: {len(left_out)} chapters of the Hebrew text cannot be lined up {left_out[:8]}")
    for key in list(wlc_to_heb):
        wlc_to_heb[key] = [r for r in wlc_to_heb[key] if r[:2] not in left_out]
    for i, r in enumerate(order):
        if r in wlc_to_eng or r[:2] in left_out:
            continue
        prev = order[i - 1] if i and order[i - 1][0] == r[0] else None
        after = order[i + 1] if i + 1 < len(order) and order[i + 1][0] == r[0] else None
        if after in wlc_to_eng and not starts_marked[wlc_to_eng[after]]:      # "...; (22-44) howbeit ...": the verse's unmarked start
            home = wlc_to_eng[after]
            wlc_to_heb[home] = [r] + wlc_to_heb.get(home, [])
        elif prev in wlc_to_eng:                                               # the tail of the verse before
            home = wlc_to_eng[prev]
            wlc_to_heb[home] = wlc_to_heb.get(home, []) + [r]
        else:
            raise BuildError(f"Hebrew map: verse {r} of the Hebrew text has no placed neighbour")
        wlc_to_eng[r] = home
        by_neighbour.append([list(r), list(home)])
    if len(by_neighbour) > MAX_BY_NEIGHBOUR:
        raise BuildError(f"Hebrew map: {len(by_neighbour)} verses of the Hebrew text unplaced {by_neighbour[:8]}")
    return jps_to_heb, jps_to_eng, wlc_to_heb, {"hebrew_chapters_numbered_as_english": [list(c) for c in as_english],
                                                "hebrew_verses_not_in_text": dropped, "hebrew_placed_by_neighbour": by_neighbour,
                                                "hebrew_chapters_left_out": [list(c) for c in left_out]}


def _label(key, refs) -> str | None:
    """The number a Hebrew-numbered version prints for the English verse `key`: None when it is the same."""
    if refs == [key]:
        return None
    (_b, c, v) = key
    first, last = refs[0], refs[-1]
    one = f"{first[2]}" if first[1] == c else f"{first[1]}:{first[2]}"
    if first == last:
        return one
    return f"{one}–{last[2]}" if last[1] == first[1] else f"{one}–{last[1]}:{last[2]}"


# ---------------------------------------------------------------------------------------------------- build
def build(src: str, out: str) -> dict:
    texts, names = {}, []                    # version -> {(book, chapter, n): (text, label)}
    kjv = None
    for vid, s in SOURCES.items():
        if "ebible" not in s:
            continue
        raw = read_vpl(src, vid)
        if vid == "kjv":
            kjv = raw
        texts[vid] = raw
    to_heb, to_eng, wlc_to_heb, map_report = hebrew_map(texts["jps"], texts["wlc"], kjv)
    done = {}
    for vid, s in SOURCES.items():
        if "ebible" not in s:
            continue
        raw, rows = texts[vid], {}
        if s.get("hebrew_text"):
            for key, refs in wlc_to_heb.items():
                if refs:
                    rows[key] = (" ".join(raw[r].strip() for r in refs), _label(key, refs))
        elif s.get("own_numbers"):
            chapters = collections.defaultdict(set)
            for (b, c, v) in raw:
                chapters[(b, c)].add(v)
            ref = collections.defaultdict(set)
            for (b, c, v) in kjv:
                ref[(b, c)].add(v)
            for key, text in raw.items():
                if chapters[key[:2]] == ref[key[:2]] and text.strip():
                    rows[key] = (text.strip(), None)
        else:
            for key, text in raw.items():
                label = None
                if s.get("hebrew_numbers"):
                    text, label = _HEB_MARK.sub("", text), _label(key, to_heb[key]) if to_heb[key] else None
                text = clean_pd(text, bool(s.get("unbracket")))
                if text:
                    rows[key] = (text, label)
        done[vid] = rows
    done["itani"] = {k: (t, None) for k, t in read_pipe(_zip_text(os.path.join(src, "itani", "clearquran-god.zip"), "edition.txt"), False).items()}
    tanzil = open(os.path.join(src, "ar", "tanzil-uthmani.txt"), encoding="utf-8").read()
    notice = "\n".join(line for line in tanzil.splitlines() if line.startswith("#"))
    if "Tanzil Project" not in notice or "Creative Commons Attribution 3.0" not in notice:
        raise BuildError("the Tanzil file does not carry its notice: refusing to build from it")
    done["ar"] = {k: (t, None) for k, t in read_pipe(tanzil, True).items()}
    for vid in ("itani", "ar"):
        if set(done[vid]) != set(done["ar"]):
            raise BuildError(f"{vid} does not number the Quran as the Arabic text does")
    translated = None
    for vid in ("sujato", "pli"):
        rows, heads, used = read_bilara(src, vid, translated)
        done[vid] = {k: (t, None) for k, t in rows.items()}
        if vid == "sujato":
            translated = used
            names += [("dhp", 0, int(r.split("-")[0]), int(r.split("-")[1]), heads.get(i, "")) for i, r in enumerate(DHP_FILES, 1)]
    gita_en, gita_sa = read_gita(os.path.join(src, "besant"))
    done["besant"] = {k: (t, None) for k, t in gita_en.items()}
    done["sa"] = {k: (t, None) for k, t in gita_sa.items()}
    cat, heads = read_catechism(os.path.join(src, "bc2", "pg14552.txt"))
    done["bc2"] = {k: (t, None) for k, t in cat.items()}
    for lesson, title in sorted(heads.items()):
        ns = [k[2] for k in cat if k[1] == lesson]
        if ns and title:
            names.append(("baltimore", 0, min(ns), max(ns), title))

    report = write_file(out, SOURCES, done, to_eng, names, notice, map_report["hebrew_chapters_left_out"])
    report.update(map_report)
    return report


def write_file(out: str, sources: dict, done: dict, to_eng: dict, names: list, notice: str, hebrew_left_out: list = ()) -> dict:
    """The file itself. done: version -> {(book, chapter, n): (text, label or None)}; to_eng: the Hebrew numbering ->
    the English, identity included; names: (work, book, first, last, name); hebrew_left_out: [book, chapter] whose
    Hebrew numbering could not be lined up (a search in the Hebrew numbering gets no card there)."""
    if os.path.exists(out):
        os.remove(out)
    db = sqlite3.connect(out)
    db.executescript(f"""
        PRAGMA application_id = {sc.APP_ID}; PRAGMA user_version = {sc.FORMAT}; PRAGMA page_size = 4096;
        CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID;
        CREATE TABLE versions(id TEXT PRIMARY KEY, work TEXT, name TEXT, short TEXT, lang TEXT, dir TEXT, rank INTEGER,
                              licence TEXT, credit TEXT, url TEXT) WITHOUT ROWID;
        CREATE TABLE chapters(version TEXT, book INTEGER, chapter INTEGER, first INTEGER, last INTEGER, data BLOB,
                              PRIMARY KEY(version, book, chapter)) WITHOUT ROWID;
        CREATE TABLE hebmap(book INTEGER, hchapter INTEGER, hverse INTEGER, chapter INTEGER, verse INTEGER,
                            PRIMARY KEY(book, hchapter, hverse)) WITHOUT ROWID;
        CREATE TABLE names(work TEXT, book INTEGER, first INTEGER, last INTEGER, name TEXT, PRIMARY KEY(work, book, first)) WITHOUT ROWID;
    """)
    report = {"versions": {}, "hebrew_renumbered": 0}
    for rank, (vid, s) in enumerate(sources.items()):
        db.execute("INSERT INTO versions VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (vid, s["work"], s["name"], s["short"], s["lang"], s.get("dir", "ltr"), rank, s["licence"], s["credit"], s["url"]))
        by = collections.defaultdict(list)
        for (book, chapter, n), (text, label) in done[vid].items():
            by[(book, chapter)].append([n, text, label] if label else [n, text])
        for (book, chapter), rows in by.items():
            rows.sort(key=lambda r: r[0])
            db.execute("INSERT INTO chapters VALUES (?,?,?,?,?,?)", (vid, book, chapter, rows[0][0], rows[-1][0],
                       zlib.compress(json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode(), 9)))
        report["versions"][vid] = {"work": s["work"], "chapters": len(by), "verses": len(done[vid]), "licence": s["licence"]}
    for heb, eng in to_eng.items():
        if heb != eng:
            db.execute("INSERT INTO hebmap VALUES (?,?,?,?,?)", (heb[0], heb[1], heb[2], eng[1], eng[2]))
            report["hebrew_renumbered"] += 1
    db.executemany("INSERT INTO names VALUES (?,?,?,?,?)", names)
    db.executemany("INSERT INTO meta VALUES (?,?)", [("role", "scripture"), ("notice:ar", notice), ("hebrew_left_out", json.dumps([list(c) for c in hebrew_left_out])),
                                                     ("sources", json.dumps({k: {"licence": v["licence"], "url": v["url"]} for k, v in sources.items()}))])
    db.commit()
    db.execute("VACUUM")
    db.close()
    report["bytes"] = os.path.getsize(out)
    return report


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    f = sp.add_parser("fetch")
    f.add_argument("--src", required=True)
    b = sp.add_parser("build")
    b.add_argument("--src", required=True)
    b.add_argument("--out", required=True)
    a = ap.parse_args()
    try:
        if a.cmd == "fetch":
            fetch(a.src)
        else:
            print(json.dumps(build(a.src, a.out), indent=1))
    except BuildError as e:
        print(f"build_scripture: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
