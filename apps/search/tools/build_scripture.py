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
The Greek text numbers seven chapters its own way (John 1 splits verse 38, Romans 14 holds the doxology the King James
prints at 16:25-27 ...). They are lined up verse by verse in _greek_lineup(), each verse carries the number its own
version prints, and `vermap` holds the version's own numbers; the build fails unless the lineup accounts for every Greek
verse of those chapters once. A differing chapter the lineup does not know is left out of the Greek.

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
DRA_CREDIT = ("Public domain. Versification data: STEPBible.org, Tyndale House Cambridge, CC BY 4.0, reduced to a Douay-Rheims to KJV verse table")
# STEPBible's versification data (Tyndale House, CC BY 4.0): read at build time for the Douay-Rheims numbering, never copied into the file
DRA_NOTICE = ("Douay-Rheims Bible, American Edition of 1899, public domain, as published by eBible.org. Verse numbering: data created by STEPBible.org "
              "based on work at Tyndale House Cambridge (CC BY 4.0, https://creativecommons.org/licenses/by/4.0/), source STEPBible.github.io/STEPBible-Data "
              "(TVTMS, Translators Versification Traditions with Methodology for Standardisation). Changed: reduced to a table of which Douay-Rheims "
              "verse is which King James verse; the data file itself is not included.")
TVTMS_URL = ("https://raw.githubusercontent.com/STEPBible/STEPBible-Data/master/Versification/TVTMS%20-%20Translators%20Versification%20"
             "Traditions%20with%20Methodology%20for%20Standardisation%20for%20Eng%2BHeb%2BLat%2BGrk%2BOthers%20-%20STEPBible.org%20CC%20BY.txt")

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
    ("dra", {"work": "bible", "name": "Douay-Rheims (1899)", "short": "Douay-Rheims", "lang": "en",
             "licence": "Public domain; verse numbering from STEPBible's TVTMS, CC BY 4.0", "credit": DRA_CREDIT,
             "url": "https://ebible.org/find/details.php?id=engDRA", "ebible": "engDRA", "douay": True,
             "files": [("tvtms.txt", TVTMS_URL)]}),
    ("itani", {"work": "quran", "name": "Clear Quran (Talal Itani)", "short": "Clear Quran", "lang": "en",
               "licence": "CC BY-ND 4.0 with the translator's added permissions (commercial use, reformatting); wording unchanged",
               "credit": "Translation by Talal Itani, ClearQuran.com", "url": "https://clearquran.com",
               "files": [("clearquran-god.zip", "https://d.clearquran.com/text/clearquran-txt-god-edition.zip")]}),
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
DATA_VERSION = "2"            # meta "data_version": 2 adds the Greek chapters lined up and the Douay-Rheims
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


# ---------------------------------------------------------------------------------------------------- the Greek lineup
def _seg(book, kc, k1, k2, vc, v1):
    """King James verses kc:k1..k2 one to one with the version's verses vc:v1.. -> {kjv key: [own keys]}."""
    return {(book, kc, k1 + i): [(book, vc, v1 + i)] for i in range(k2 - k1 + 1)}


def _greek_lineup() -> dict:
    """The New Testament chapters whose verse numbers the Byzantine Greek text (eBible grcbyz) does not share with the King
    James, line by line against the King James, read from both texts on 2026-12-08. {kjv key: [Greek keys]}. A King James
    verse with no Greek verse is simply absent (Mark 7:16, which this Greek text omits; 2 Corinthians 13:13, which the
    Greek verse 12 holds together with 12).
      Mark 7        Greek 1-15 = KJV 1-15; KJV 16 is not in the Greek text; Greek 17-37 = KJV 17-37.
      John 1        Greek 1-37 = KJV 1-37; KJV 38 = Greek 38 + 39 (the Greek splits "What seek ye?" off); Greek 40-52 = KJV 39-51.
      Romans 14     Greek 1-23 = KJV 1-23; Greek 24-26 is the doxology, which the King James prints as 16:25-27.
      Romans 16     Greek 1-24 = KJV 1-24; KJV 25-27 = Greek 14:24-26.
      2 Corinthians 13  Greek 1-12 = KJV 1-12 (Greek 12 holds 12 and 13); Greek 13 = KJV 14.
      3 John        Greek 1-13 = KJV 1-13; KJV 14 = Greek 14 + 15.
      Revelation 15 Greek 1-7 = KJV 1-7; KJV 8 = Greek 8 + 9.
    STEPBible's TVTMS lists the 2 Corinthians and 3 John differences in the same way ("2Co.13:13=2Co.13:14", "3Jn.1:14-15")."""
    L = {}
    L.update(_seg(41, 7, 1, 15, 7, 1)); L.update(_seg(41, 7, 17, 37, 7, 17))
    L.update(_seg(43, 1, 1, 37, 1, 1)); L[(43, 1, 38)] = [(43, 1, 38), (43, 1, 39)]; L.update(_seg(43, 1, 39, 51, 1, 40))
    L.update(_seg(45, 14, 1, 23, 14, 1))
    L.update(_seg(45, 16, 1, 24, 16, 1)); L.update(_seg(45, 16, 25, 27, 14, 24))
    L.update(_seg(47, 13, 1, 12, 13, 1)); L[(47, 13, 14)] = [(47, 13, 13)]
    L.update(_seg(64, 1, 1, 13, 1, 1)); L[(64, 1, 14)] = [(64, 1, 14), (64, 1, 15)]
    L.update(_seg(66, 15, 1, 7, 15, 1)); L[(66, 15, 8)] = [(66, 15, 8), (66, 15, 9)]
    return L


MAX_GREEK_LEFT_OUT = 2        # NT chapters of the Greek text left out because their numbers differ and are not in the lineup (none today)


def greek_rows(raw: dict, kjv: dict) -> tuple[dict, dict, list]:
    """The Greek text filed under the King James chapter and verse. -> ({kjv key: (text, label)}, {Greek key: kjv key} where
    they differ, the chapters left out). A chapter with the King James's own verse numbers is filed as it is. A chapter
    whose numbers differ is lined up by _greek_lineup(), and the build fails unless that table accounts for every verse of
    the Greek chapters it touches exactly once, and for no verse the Greek text lacks: a changed source stops the build
    rather than showing a neighbouring verse as the one asked for. A differing chapter that is not in the table is left
    out of the Greek (MAX_GREEK_LEFT_OUT)."""
    def sets(d):
        out = collections.defaultdict(set)
        for (b, c, v) in d:
            out[(b, c)].add(v)
        return out
    have, ref = sets(raw), sets(kjv)
    lineup = _greek_lineup()
    touched = {k[:2] for k in lineup} | {r[:2] for refs in lineup.values() for r in refs}
    differ = {ch for ch in have if have[ch] != ref.get(ch)}
    for ch in sorted(touched):
        if ch not in differ:
            raise BuildError(f"Greek lineup: chapter {ch} now has the King James's verse numbers: the lineup is out of date")
    claimed = collections.Counter(r for refs in lineup.values() for r in refs)
    for key, refs in lineup.items():
        if key not in kjv or any(r not in raw for r in refs):
            raise BuildError(f"Greek lineup: {key} -> {refs} names a verse the texts do not have")
    for ch in touched:
        want = {(ch[0], ch[1], v) for v in have[ch]}
        if {r for r in claimed if r[:2] == ch} != want or any(n != 1 for n in claimed.values()):
            raise BuildError(f"Greek lineup: chapter {ch} is not accounted for verse by verse: "
                             f"{sorted(want - set(claimed))[:6]} unplaced, {sorted(r for r in claimed if r[:2] == ch and r not in want)[:6]} not in the Greek")
    left_out = sorted(ch for ch in differ if ch not in touched and ch[0] > sc.OT_BOOKS)
    if len(left_out) > MAX_GREEK_LEFT_OUT:
        raise BuildError(f"Greek lineup: {len(left_out)} chapters have other verse numbers than the King James {left_out[:8]}")
    rows, to_kjv = {}, {}
    for key, refs in lineup.items():
        text = " ".join(raw[r].strip() for r in refs if raw[r].strip())
        if text:
            rows[key] = (text, _label(key, refs))
        for r in refs:
            if r != key:
                to_kjv[r] = key
    for key, text in raw.items():
        if key[:2] not in differ and text.strip():
            rows[key] = (text.strip(), None)
    return rows, to_kjv, [list(ch) for ch in left_out]


# ---------------------------------------------------------------------------------------------------- the Douay-Rheims lineup
# STEPBible's TVTMS (Tyndale House, CC BY 4.0) lists, for each place where the Bibles number differently, which verse of the
# Latin tradition (the Vulgate, which the Douay-Rheims translates) is which verse of the King James. Only a derived table of
# it goes into scripture.sqlite (the Douay verse -> the King James verse); STEPBible asks that the file itself not be posted.
TVTMS_CODES = {"Sng": "SOL", "Ezk": "EZE", "Jol": "JOE", "Nam": "NAH", "Mrk": "MAR", "Jhn": "JOH", "Php": "PHI", "Jas": "JAM", "Jud": "JUD",
               "1Jn": "1JO", "2Jn": "2JO", "3Jn": "3JO", "Phm": "PHM"}
_TVTMS_REF = re.compile(r"^([1-3]?[A-Za-z]+)\.(\d+):(\d+|Title)(?:[!.]\w+)?(?:-(?:(\d+):)?(\d+)(?:[!.]\w+)?)?$")
_TVTMS_ALIGN = frozenset(("OneToOne", "SubdividedVerse", "MergedVerse", "MergedPrevVerse", "MergedFollVerse", "TextMayBeMissing", "StartDifferent",
                          "Colophon", "PassageMissing", "DuplicateTarget"))
MIN_TVTMS_PAIRS = 2000        # the Latin-to-King-James rows the condensed data holds for the 66 books (3,7xx on 2026-12-08)
MAX_DOUAY_LEFT_OUT = 24       # chapters of the 66 books whose Douay verses cannot be lined up (16 today: 8 with other verse counts, 8 more by their text)
MAX_DOUAY_ONLY = 12           # chapters the Douay has and the King James does not (Daniel 13-14, Esther 11-16 today)
DOUAY_MIN_MEAN = 0.35         # the mean over every lined-up verse (0.54 on 2026-12-08)
DOUAY_MIN_SIMILARITY = 0.12   # a lined-up chapter whose Douay verses share this little with their King James partners is not lined up
_STOP = frozenset("the and of to in that he his him they them for with was is not but have had all unto thou thee thy shall will which from by as "
                  "be it on are were this their there when then said lord god into upon who whom hath doth also out may what one men man her she "
                  "you your our we us me my an or at those these shalt".split())


def _code(abbr: str) -> str:
    return TVTMS_CODES.get(abbr, abbr.upper())


def _tvtms_refs(tok: str):
    """"Psa.21:3-32" -> [(book, 21, 3), ..., (book, 21, 32)] in eBible's codes; a Title is verse 1 (eBible's King James files the
    title with the first verse); None for a token that names no verse of the 66 books."""
    tok = tok.strip()
    if not tok or tok == "NoVerse" or tok.startswith("Absent"):
        return None
    out = []
    for part in tok.split(","):
        m = _TVTMS_REF.match(part.strip().split(" ")[0])
        book = sc._BOOK_BY_CODE.get(_code(m.group(1))) if m else None
        if book is None:
            return None
        c, v, c2, v2 = int(m.group(2)), m.group(3), m.group(4), m.group(5)
        v = 1 if v == "Title" else int(v)
        if v2 is None:
            out.append((book, c, v))
        elif c2 and int(c2) != c:
            out += [(book, c, v), (book, int(c2), int(v2))]
        else:
            out += [(book, c, x) for x in range(v, int(v2) + 1)]
    return out


def read_tvtms_latin(text: str) -> list:
    """TVTMS's condensed data -> [(king james refs, latin refs)] for the 66 books: the rows in which both columns name verses.
    A row with one verse on one side and several on the other pairs each of the several with the one."""
    lines = text.replace("\r\n", "\n").split("\n")
    start = next((i for i, ln in enumerate(lines) if ln.startswith("#DataStart(Condensed)")), None)
    end = next((i for i, ln in enumerate(lines) if ln.startswith("#DataStart(Expanded)")), None)
    if start is None or end is None:
        raise BuildError("TVTMS: no condensed data section")
    pairs, header = [], None
    for ln in lines[start + 1:end]:
        if ln.startswith("#"):
            continue
        cells = [c.strip() for c in ln.split("\t")]
        if ln.startswith("$"):
            header = [c for c in cells[1:] if c]
            continue
        if cells[0] == "BIBLES":
            header = [c for c in cells[1:] if c]
        elif cells[0] in _TVTMS_ALIGN or cells[0].startswith("LongVerse"):
            if not header:
                continue
            k = next((i for i, h in enumerate(header) if h.startswith(("English KJV", "Eng-KJV"))), None)
            lt = next((i for i, h in enumerate(header) if h.startswith("Latin") and not re.match(r"Latin\d|LatinUnd", h)), None)
            if k is None or lt is None or max(k, lt) + 1 >= len(cells):
                continue
            kr, lat = cells[k + 1], cells[lt + 1]
            mk, ml = re.search(r"\[=([^\]]+)\]", kr), re.search(r"\[=([^\]]+)\]", lat)
            if kr.startswith("Absent"):
                continue                                   # this King James verse is merged into another: that row says where
            kx, lx = _tvtms_refs(kr), _tvtms_refs(ml.group(1) if lat.startswith("Absent") and ml else lat)
            if not kx or not lx:
                continue
            if len(kx) == len(lx):
                pairs.append(list(zip(kx, lx)))
            elif len(kx) == 1:
                pairs.append([(kx[0], x) for x in lx])
            elif len(lx) == 1:
                pairs.append([(x, lx[0]) for x in kx])
    flat = [p for group in pairs for p in group]
    if len(flat) < MIN_TVTMS_PAIRS:
        raise BuildError(f"TVTMS: only {len(flat)} Latin-to-King-James verse pairs read: the file has changed")
    return flat


def _words(text: str) -> set:
    return {w[:5] for w in re.findall(r"[a-z]+", text.lower()) if len(w) > 3 and w not in _STOP}


def similarity(a: str, b: str):
    """Share of the content words (first five letters) two verses have in common; None when either has none."""
    x, y = _words(a), _words(b)
    return len(x & y) / len(x | y) if x and y else None


def douay_lineup(dra: dict, kjv: dict, pairs: list) -> tuple[dict, dict, dict]:
    """The Douay-Rheims filed under the King James chapter and verse. -> ({kjv key: (text, label)}, {douay key: kjv key} where
    they differ, report).

    TVTMS says which Latin verse is which King James verse (`pairs`); a King James verse it does not mention is the same
    number. A Douay chapter is lined up only when the verses the table predicts for it are exactly the verses the Douay
    has (a Psalm 50 that counts its title as verses 1-2, Psalm 22 holding the King James's 23). A chapter that differs
    (Genesis 5, Nehemiah 7, Psalm 19 ...) is left out, as is a chapter no King James verse corresponds to (Daniel 13-14, Esther
    11-16). Then every lined-up verse is measured against its King James partner: a chapter whose verses share
    DOUAY_MIN_SIMILARITY or less with them is left out too, and a mean under DOUAY_MIN_MEAN fails the build, so a table
    that has gone wrong cannot put a verse under the wrong number."""
    l2k = collections.defaultdict(list)
    covered = set()
    for k, l in pairs:
        covered.add(k)
        if k in kjv and k not in l2k[l]:
            l2k[l].append(k)
    for k in kjv:
        if k not in covered and k not in l2k[k]:
            l2k[k].append(k)

    def by_chapter(keys):
        out = collections.defaultdict(set)
        for (b, c, v) in keys:
            out[(b, c)].add(v)
        return out
    have, predicted = by_chapter(dra), by_chapter(l2k)
    only = sorted(ch for ch in have if ch not in predicted)               # no King James verse is this chapter's (Daniel 13, Esther 11 ...)
    left_out = sorted(ch for ch in have if ch in predicted and have[ch] != predicted[ch])
    if len(only) > MAX_DOUAY_ONLY or len(left_out) > MAX_DOUAY_LEFT_OUT:
        raise BuildError(f"Douay lineup: {len(left_out)} chapters cannot be lined up {left_out[:8]}, {len(only)} have no King James chapter {only[:8]}")
    skip, low, means = set(left_out) | set(only), [], {}
    while True:
        accepted = [ch for ch in have if ch not in skip]
        claims = collections.defaultdict(list)
        for l, ks in l2k.items():
            if l[:2] in skip or not ks or l not in dra:
                continue
            for k in ks:
                claims[k].append(l)
        for key in list(claims):
            claims[key] = sorted(claims[key])
        filed, to_kjv = _place(claims)
        unplaced = sorted({r[:2] for r in dra if r[:2] not in skip and r not in to_kjv})
        sims = collections.defaultdict(list)
        for key, refs in filed.items():
            if refs:
                x = similarity(" ".join(dra[r] for r in refs), kjv[key])
                if x is not None:
                    sims[refs[0][:2]].append(x)
        means = {ch: sum(v) / len(v) for ch, v in sims.items()}
        bad = sorted({ch for ch, m in means.items() if m <= DOUAY_MIN_SIMILARITY} | set(unplaced))
        if not bad:
            break
        low += [ch for ch in bad if ch not in skip]
        skip |= set(bad)
        if len(left_out) + len(low) > MAX_DOUAY_LEFT_OUT:
            raise BuildError(f"Douay lineup: {len(left_out) + len(low)} chapters cannot be lined up; by their text {sorted(low)[:8]}")
    allv = [x for v in sims.values() for x in v]
    mean = sum(allv) / len(allv) if allv else 0
    if mean < DOUAY_MIN_MEAN:
        raise BuildError(f"Douay lineup: the Douay verses share {mean:.2f} of their words with their King James partners, not {DOUAY_MIN_MEAN}")
    rows, renumbered = {}, {}
    for key, refs in filed.items():
        if refs:
            rows[key] = (" ".join(dra[r].strip() for r in refs), _label(key, refs))
    for r, key in to_kjv.items():
        if r != key:
            renumbered[r] = key
    return rows, renumbered, {"douay_left_out": [list(c) for c in sorted(set(left_out) | set(low))], "douay_only": [list(c) for c in only],
                              "douay_left_out_by_text": [list(c) for c in sorted(low)], "douay_mean_similarity": round(mean, 3),
                              "douay_lowest": [[list(ch), round(m, 3)] for m, ch in sorted((m, ch) for ch, m in means.items())[:5]]}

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
    done, vermaps, lefts = {}, {}, {}
    for vid, s in SOURCES.items():
        if "ebible" not in s:
            continue
        raw, rows = texts[vid], {}
        if s.get("hebrew_text"):
            for key, refs in wlc_to_heb.items():
                if refs:
                    rows[key] = (" ".join(raw[r].strip() for r in refs), _label(key, refs))
        elif s.get("own_numbers"):
            rows, greek_map, greek_left_out = greek_rows(raw, kjv)
            vermaps[vid] = greek_map
            lefts[vid] = greek_left_out
        elif s.get("douay"):
            pairs = read_tvtms_latin(open(os.path.join(src, vid, "tvtms.txt"), encoding="utf-8-sig").read())
            rows, dra_map, dra_report = douay_lineup(raw, kjv, pairs)
            rows = {k: (clean_pd(t, False), lab) for k, (t, lab) in rows.items()}
            vermaps[vid] = dra_map
            lefts[vid] = dra_report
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

    report = write_file(out, SOURCES, done, to_eng, names, notice, map_report["hebrew_chapters_left_out"], extra_meta={
        "byz_left_out": json.dumps(lefts["byz"]),
        "notice:dra": DRA_NOTICE, "dra_left_out": json.dumps(lefts["dra"]["douay_left_out"]), "dra_only": json.dumps(lefts["dra"]["douay_only"])}, vermaps=vermaps)
    report.update(map_report)
    report.update(lefts["dra"])
    return report


def write_file(out: str, sources: dict, done: dict, to_eng: dict, names: list, notice: str, hebrew_left_out: list = (), extra_meta: dict | None = None, vermaps: dict | None = None) -> dict:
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
        CREATE TABLE vermap(version TEXT, book INTEGER, vchapter INTEGER, vverse INTEGER, chapter INTEGER, verse INTEGER,
                            PRIMARY KEY(version, book, vchapter, vverse)) WITHOUT ROWID;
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
    for vid, m in (vermaps or {}).items():              # a version's own numbering -> the King James's, where they differ
        db.executemany("INSERT INTO vermap VALUES (?,?,?,?,?,?)", [(vid, k[0], k[1], k[2], e[1], e[2]) for k, e in sorted(m.items())])
        report.setdefault("vermap", {})[vid] = len(m)
    db.executemany("INSERT INTO names VALUES (?,?,?,?,?)", names)
    db.executemany("INSERT INTO meta VALUES (?,?)", [("data_version", DATA_VERSION), *(extra_meta or {}).items(), ("role", "scripture"), ("notice:ar", notice), ("hebrew_left_out", json.dumps([list(c) for c in hebrew_left_out])),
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
