"""Translation answers: "translate thank you to spanish", "how do you say hello in japanese", "gracias in english".

The words are translated by Hy-MT2-1.8B (Tencent, Apache-2.0; Q4_K_M GGUF on llama.cpp's server), a service beside the
engine (SEARCH_TRANSLATE_URL). It was picked by a bake-off on 2026-12-18: 20 directions, Clef-judged, 85
of 100 against Opus-MT's 74, and the only candidate that did Chinese, Japanese and Korean out of English; ~0.6 s a
phrase on a 4-core desktop CPU. So it is asked only on the page's full search (full=1), never while typing, and never
stored: an answer is built per request, like the weather. The model runs beside the search (Jobs), and a page that asks
with live=1 gets its results at once and the words as they are written.

    parse(q, known) -> (text, target_code) or None      which words, into which language (no model call)
    answer(q, known, ask) -> the answer box, or None    ask(text, target_name) -> the model's translation

A search asks for a translation when it names a target language and the words: "translate X to/into/in L", "how do
you say X in L", "what is X in L", "L for X", "L word for X", "X in L" (short X only, see _bare_ok), and into English
"translate X" / "X in english" / "X meaning" / "what does X mean" when X is not English. The source language is
never asked for: the model reads it. Plain English words never go "into English" (that is the dictionary's box).

`known(word)` says whether a word is English (word_answers.Store.known); without it only the forms that name a
target language are answered.
"""
from __future__ import annotations

import re
import threading
import time

MAX_TEXT = 200

# Hy-MT2's languages (its model card tags), by the names a search uses. Code -> display name.
# Not listed: Mongolian and Kazakh. The model writes them in the traditional Mongolian and the Arabic script (the small one
# answered "hello in mongolian" in Burmese letters), where a search wants Cyrillic (2026-12-19).
LANGS = {
    "en": "English", "zh": "Chinese", "fr": "French", "pt": "Portuguese", "es": "Spanish", "ja": "Japanese",
    "tr": "Turkish", "ru": "Russian", "ar": "Arabic", "ko": "Korean", "th": "Thai", "it": "Italian", "de": "German",
    "vi": "Vietnamese", "ms": "Malay", "id": "Indonesian", "tl": "Filipino", "hi": "Hindi", "pl": "Polish",
    "cs": "Czech", "nl": "Dutch", "km": "Khmer", "my": "Burmese", "fa": "Persian", "gu": "Gujarati", "ur": "Urdu",
    "te": "Telugu", "mr": "Marathi", "he": "Hebrew", "bn": "Bengali", "ta": "Tamil", "uk": "Ukrainian",
    "bo": "Tibetan", "ug": "Uyghur",
}
ALIASES = {
    "mandarin": "zh", "chinese mandarin": "zh", "simplified chinese": "zh", "tagalog": "tl", "farsi": "fa",
    "brazilian portuguese": "pt", "castilian": "es", "mexican spanish": "es", "flemish": "nl",
}
_BY_NAME = {v.lower(): k for k, v in LANGS.items()} | ALIASES
_LANG = "|".join(sorted((re.escape(n) for n in _BY_NAME), key=len, reverse=True))

_FORMS = [  # (pattern, text group, language group or None for English)
    (re.compile(rf"^(?:please )?translate (?P<x>.+?) from (?:{_LANG})(?: (?:to|into) (?P<l>{_LANG}))?$"), "x", "l"),
    (re.compile(rf"^(?:please )?translate (?P<x>.+?) (?:to|into|in) (?P<l>{_LANG})$"), "x", "l"),
    (re.compile(rf"^how (?:do|would|can|should) (?:you|i|we) (?:say|write|spell) (?P<x>.+?) in (?P<l>{_LANG})$"), "x", "l"),
    (re.compile(rf"^how to (?:say|write) (?P<x>.+?) in (?P<l>{_LANG})$"), "x", "l"),
    (re.compile(rf"^what(?:'s| is) (?P<x>.+?) in (?P<l>{_LANG})$"), "x", "l"),
    (re.compile(rf"^(?P<l>{_LANG}) (?:word |phrase |translation )?for (?P<x>.+)$"), "x", "l"),
    (re.compile(r"^what does (?P<x>.+?) mean(?: in english)?$"), "x", None),
    (re.compile(rf"^(?P<x>.+?) in (?P<l>{_LANG})$"), "x", "l"),                      # short X only (_bare_ok)
    (re.compile(rf"^(?P<x>.+?) (?:translated |translation )(?:to |into |in )?(?P<l>{_LANG})$"), "x", "l"),
    (re.compile(r"^(?:please )?translate (?P<x>.+)$"), "x", None),                     # into English, X not English
    (re.compile(r"^(?P<x>.+?) (?:meaning|means|translation)(?: in english)?$"), "x", None),
]
_BARE = _FORMS[7][0]
_ASKS_THINGS = {_FORMS[4][0], _FORMS[5][0], _FORMS[7][0], _FORMS[8][0]}     # forms where X may be a thing looked for

# "movies in spanish" asks for Spanish films, not the word: what a bare "X in L" names when it asks for things
CONTENT = {
    "movie", "movies", "film", "films", "show", "shows", "series", "song", "songs", "music", "news", "book", "books",
    "bible", "radio", "tv", "television", "channel", "channels", "class", "classes", "lesson", "lessons", "course",
    "courses", "podcast", "podcasts", "netflix", "youtube", "keyboard", "subtitles", "dubbed", "speakers", "school",
    "schools", "tutor", "teacher", "jobs", "job", "church", "mass", "newspaper", "newspapers", "games", "app", "apps",
    "alphabet", "numbers", "colors", "colours", "days", "months", "grammar", "verbs", "conjugation", "names",
    "accent", "dictionary", "translator", "translation", "fluent", "learn", "learning", "speak", "speaking",
    "restaurant", "restaurants", "food", "recipes", "cuisine", "near", "free", "online", "best", "top",
    # "spanish for beginners": who a course is for
    "beginners", "beginner", "kids", "children", "dummies", "adults", "travelers", "travellers", "business", "nurses",
    "doctors", "babies", "toddlers", "seniors", "students", "everyone", "dummy",
}
GREETINGS = {"cheers", "thanks", "congratulations", "regards", "greetings", "kudos", "condolences", "blessings"}
_CONTENT_SUFFIX = re.compile(r"\b(?:words?|phrases?|sayings?|quotes?|slang|swear words?|insults?|idioms?)$")


def _norm(q: str) -> str:
    return re.sub(r"\s+", " ", q.strip().lower().replace("’", "'")).strip(" ?!.")


def _unquote(x: str) -> str:
    x = x.strip()
    if len(x) >= 2 and x[0] in "\"'“‘«" and x[-1] in "\"'”’»":
        x = x[1:-1].strip()
    return x


def _words(x: str) -> list[str]:
    return re.findall(r"[a-z]+(?:'[a-z]+)?", x.lower())


def _latin(x: str) -> bool:
    return not re.search(r"[^\x00-\u024f\s\d\W]", x)


# English words the words file does not hold: WordNet has nouns, verbs, adjectives and adverbs only
FUNCTION = set("""a an the i me my mine you your yours you're he him his she her hers it its it's we us our they them
their this that these those who whom whose which what where when why how is am are was were be been being do does did
don't doesn't didn't have has had will would can could shall should may might must not no yes to of in on at by for
with from into onto about over under up down out off than then and or but if so as too very just i'm i've i'll i'd
we're they're there here please let's can't won't isn't aren't wasn't""".split())


# the words of the language names are English ("korean drama"); WordNet does not hold most of them
_NAME_WORDS = {w for n in _BY_NAME for w in n.split()}
# "translate pdf": what a person wants translated, not words to translate
OBJECTS = {"pdf", "document", "documents", "doc", "docx", "file", "files", "page", "website", "site", "webpage", "image",
           "picture", "photo", "video", "audio", "text", "voice", "sentence", "paragraph", "app", "this", "that", "it",
           "subtitles", "url", "link", "email", "letter", "screenshot"}


def _english(x: str, known) -> bool:
    """Every word of x is an English word (the words file). Non-Latin text is never English."""
    if not _latin(x):
        return False
    ws = _words(x)
    return bool(ws) and known is not None and all(w in FUNCTION or w in GREETINGS or w in _NAME_WORDS or known(w) or known(w.capitalize()) for w in ws)


def _bare_ok(x: str, known) -> bool:
    """'X in L' with nothing else said: a short phrase, no thing a person looks for in that language."""
    ws = _words(x)
    if not ws or len(ws) > 6 or not known:
        return False
    if any(w in CONTENT for w in ws) or _CONTENT_SUFFIX.search(x):
        return False
    if len(ws) == 1 and ws[0].endswith("s") and len(ws[0]) > 3 and known(ws[0][:-1]) and ws[0] not in GREETINGS:
        return False                    # "dogs in spanish" is likely the plural asked for, but "colors", "animals" are lists
    return _english(x, known)


def parse(q: str, known=None) -> tuple[str, str] | None:
    """(text, target code) or None. `text` keeps the search's own casing and accents (only trimmed and unquoted)."""
    if not q or len(q) > MAX_TEXT + 40:
        return None
    n = _norm(q)
    for pat, xg, lg in _FORMS:
        m = pat.match(n)
        if not m:
            continue
        x = _unquote(m.group(xg))
        if lg is None and _words(x)[:1] in (["is"], ["are"], ["was"]):
            return None                 # "is farrey in english": the end of a question, cut off
        if lg is None and any(w in OBJECTS for w in _words(x)):
            return None
        if lg is None and re.search(r"\b(?:to|into|in) [a-z]+$", x):
            return None                 # "translate friend into greek": a language this model does not have
        target = _BY_NAME.get(m.group(lg)) if lg and m.group(lg) else "en"
        if not x or len(x) > MAX_TEXT or not target:
            return None
        if pat in _ASKS_THINGS and (any(w in CONTENT for w in _words(x)) or _CONTENT_SUFFIX.search(x)):
            return None
        into_en = target == "en" and (not _latin(x) or (known is not None and not _english(x, known) and len(_words(x)) <= 6))
        if pat is _BARE and not (_bare_ok(x, known) or into_en):
            return None
        if target == "en":
            # into English only for words that are not English already: "translate hello" or "serendipity meaning" is
            # the dictionary's question, not this one. Without the words file only non-Latin text qualifies.
            if known is None and _latin(x):
                return None
            if _english(x, known):
                return None
        elif lg is None:
            return None
        # the text in the search's own casing: the same span of the original string
        lo = q.lower().replace("’", "'")
        i = lo.find(x.lower())
        return (q[i:i + len(x)] if i >= 0 else x), target
    return None


def clean(out: str, text: str) -> str | None:
    """The model's reply as an answer, or None: empty, the words back unchanged, or more than a translation."""
    if not out:
        return None
    out = out.strip().strip("`").strip()
    out = _unquote(out)
    if not out or out.lower().strip(" .!?") == text.lower().strip(" .!?"):
        return None
    if "\n" in out or len(out) > 4 * len(text) + 40:
        return None
    return out


TABLE_APP_ID, TABLE_FORMAT = 0x54524E54, 1       # "TRNT": the ready-answers table


def table_key(text: str) -> str:
    """How the ready-answers table names an English text: case, punctuation and spacing do not matter, an apostrophe does
    (the table also lists the common text without it). The builder (tools/build_translate_table.py) uses this function."""
    import unicodedata
    t = unicodedata.normalize("NFKC", text).casefold().replace("’", "'")
    return re.sub(r"\s+", " ", re.sub(r"[^\w' ]", " ", t)).strip()


class Table:
    """translate-table.sqlite, read-only, one connection per thread: t(key, lang, n, out, note), the translations of common
    English words and phrases made ahead of time by the large Hy-MT2 model and checked. note is "" or a short label
    that tells two meanings of one text apart ("animal", "sports bat")."""

    def __init__(self, path: str):
        import threading
        self.path = path
        self._local = threading.local()
        if self.db.execute("PRAGMA application_id").fetchone()[0] != TABLE_APP_ID or self.db.execute("PRAGMA user_version").fetchone()[0] != TABLE_FORMAT:
            raise RuntimeError(f"{path}: not a translation table of format {TABLE_FORMAT}")

    @property
    def db(self):
        import sqlite3
        c = getattr(self._local, "db", None)
        if c is None:
            c = self._local.db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False)
        return c

    def get(self, text: str, target: str) -> list:
        """[(translation, label), ...] in the table's order, [] when the text is not listed for that language."""
        return self.db.execute("SELECT out, note FROM t WHERE key = ? AND lang = ? ORDER BY n", (table_key(text), target)).fetchall()


def from_table(text: str, target: str, table) -> str | None:
    """The table's answer as one line: "Murciélago (animal) · Bate (sports bat)" when the text has two meanings."""
    if table is None or target == "en":
        return None
    rows = table.get(text, target)
    if not rows:
        return None
    if len(rows) == 1:
        return rows[0][0]
    return " · ".join(f"{o} ({n})" if n else o for o, n in rows)


def answer(q: str, known, ask, table=None) -> dict | None:
    """`ask` may be None: then only the table answers (an install without the translation server)."""
    got = parse(q, known)
    if got is None:
        return None
    text, target = got
    out = from_table(text, target, table)
    ready = out is not None
    if out is None and ask is not None:
        out = clean(ask(text, LANGS[target]), text)
    if out is None:
        return None
    return box(text, target, out, ready=ready)


def box(text: str, target: str, out: str, **marks) -> dict:
    """The answer box. marks that are true are kept: ready (from the table), pending (the words so far, more to come)."""
    return {"answer": out, "title": f"“{text}” in {LANGS[target]}",
            "detail": "Machine translation, Hy-MT2 (Tencent, Apache 2.0)",
            "question": "translate", "source": "Hy-MT2", "target": target, **{k: True for k, v in marks.items() if v}}


def partial(out: str, text: str) -> str:
    """The words so far, as a page may show them: one line, no opening quote or code mark, and nothing while they only
    repeat the question (clean() gives no answer for that, and a word that appears and goes again is worse than a wait)."""
    out = out.lstrip().lstrip("`\"“‘«").split("\n", 1)[0].strip()
    return "" if text.lower().startswith(out.lower()) or len(out) > 4 * len(text) + 40 else out


def stream_chat(url: str, text: str, target: str, timeout_s: float, key: str = ""):
    """The model's reply piece by piece (llama.cpp's server, the prompt of the model card). Leaving the loop early closes the
    connection, and the server stops generating (measured 2026-12-20). timeout_s is the longest silence, not the whole reply."""
    import json
    import urllib.request
    prompt = (f"Translate the following text into {target}. Note that you should only output the translated result "
              f"without any additional explanation:\n\n{text}")
    body = json.dumps({"messages": [{"role": "user", "content": prompt}], "temperature": 0, "max_tokens": 256, "stream": True}).encode()
    head = {"Content-Type": "application/json", **({"Authorization": f"Bearer {key}"} if key else {})}
    with urllib.request.urlopen(urllib.request.Request(f"{url}/v1/chat/completions", body, head), timeout=timeout_s) as r:
        for line in r:
            if not line.startswith(b"data: {"):
                continue
            d = json.loads(line[6:])
            if d.get("error"):
                raise RuntimeError("the translation server reported an error")
            piece = ((d.get("choices") or [{}])[0].get("delta") or {}).get("content")
            if piece:
                yield piece


class Job:
    """One translation under way: the text so far, and whether it is finished. `out` is "" when it failed."""

    def __init__(self, clock):
        self.out, self.done, self.ended = "", False, 0.0
        self.asked = clock()                    # when someone last asked for it
        self.finished = threading.Event()


class Jobs:
    """Translations run beside the search, one job per text and language however many ask. stream(text, target) yields
    the pieces. A job nobody has asked about for ABANDON_S is dropped, so a closed page does not hold the one-at-a-time model;
    a finished one is kept KEEP_S for the page that is still asking (a failed one too: it is not started again at once).
    A failure rests the model for REST_S: a server that is down would cost every asker the wait. Running out of total_s is
    slowness, not a failure, and rests nothing (before 2026-12-20 one long sentence turned translation off for everyone)."""
    ABANDON_S, KEEP_S, REST_S = 10.0, 60.0, 60.0

    def __init__(self, stream, total_s: float, most: int, clock=time.monotonic):
        self.stream, self.total_s, self.most, self.clock = stream, total_s, most, clock
        self.jobs: dict = {}
        self.lock = threading.Lock()
        self.down_until = 0.0

    def start(self, text: str, target: str) -> Job | None:
        """The job for this text, begun now unless it is known; None while the model rests or enough are waiting."""
        now, key = self.clock(), (text, target)
        with self.lock:
            for k in [k for k, j in self.jobs.items() if j.done and now - j.ended > self.KEEP_S]:
                del self.jobs[k]
            job = self.jobs.get(key)
            if job is not None:
                job.asked = now
                return job
            if now < self.down_until or sum(not j.done for j in self.jobs.values()) >= self.most:
                return None
            job = self.jobs[key] = Job(self.clock)
        threading.Thread(target=self._run, args=(key, job), name="translate", daemon=True).start()
        return job

    def wait(self, job: Job, wait_s: float) -> None:
        """Until the job is finished, wait_s at most."""
        job.finished.wait(wait_s)
        job.asked = self.clock()

    def _run(self, key, job: Job) -> None:
        end, keep, whole = self.clock() + self.total_s, True, False
        pieces = None
        try:
            pieces = self.stream(*key)
            for piece in pieces:
                job.out += piece
                now = self.clock()
                if now > end:
                    break
                if now - job.asked > self.ABANDON_S:
                    keep = False
                    break
            else:
                whole = True
        except Exception as e:  # noqa: BLE001          the kind only: the text is a search
            import sys
            print(f"translation failed: {type(e).__name__}", file=sys.stderr, flush=True)
            with self.lock:
                self.down_until = self.clock() + self.REST_S
        finally:
            if pieces is not None and hasattr(pieces, "close"):
                pieces.close()
            with self.lock:
                if not whole:
                    job.out = ""                # half a sentence is not a translation
                job.ended, job.done = self.clock(), True
                if not keep:
                    self.jobs.pop(key, None)
            job.finished.set()
