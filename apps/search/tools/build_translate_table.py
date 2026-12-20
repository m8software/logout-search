#!/usr/bin/env python3
"""The ready-answers table for translation searches: translate-table.sqlite, read by serve/api/translate_answers.Table.

  build_translate_table.py WORK [--bt]

WORK holds the item lists and the large model's outputs (Hy-MT2-30B-A3B, Apache-2.0, run on rented GPU; the runner and the
scoring scripts are kept with the work folder, not here):
  items-final.tsv, items-gap.tsv     id, English text, meaning note or "", topic   (written for this table; no outside phrasebook;
                                     kept with labels.tsv in tools/translate-table/)
  out/, out-gap/                     the translation of every item, with its note when it has one, one file per language
  out-nonote/                        the noted items again without the note
  out-same/                          a retry, with a note, of un-noted words that came back unchanged
  items-gap2.tsv, out-gap2/          a short hand list of very common phrases the first lists lacked
  bt-cosine.json                     per language, "key<tab>translation" -> how close the back-translation's meaning is to the
                                     English or to the entry's note (0..1); 1 when it came back untranslated
  labels.tsv                         key, note, the short label shown beside a meaning
--bt writes bt1/items-<lang>.tsv, the back-translation items, before bt-cosine.json exists.

Which version is kept was decided on a test set with human references (500 phrases, 10 languages, chrF: live small model 68.0,
this table 73.6): a single word with a meaning note keeps the noted translation; a phrase keeps the plain one (the model
translated the note itself), except idioms and texts with two or more real meanings, which are noted and labelled.
An output identical to the English is kept when the entry had a note, or the retry with a note still gave it (a loanword), or
it is the same in 6 or more Latin-script languages. Meanings whose translations agree in 40% of the languages are one meaning.
The round trip (ROUND_TRIP_MIN) and the two languages left out (LEFT_OUT) are explained where they are set. Standard library only."""
import collections, glob, json, os, re, sqlite3, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "serve", "api"))
from translate_answers import TABLE_APP_ID, TABLE_FORMAT, table_key as key
W = os.path.join(os.path.abspath(sys.argv[1]), "")
NONLATIN = set("zh ja ru ar ko th hi km my fa gu ur te mr he bn ta uk bo kk mn ug".split())
LAT = "es fr de it pt nl pl cs tr vi ms id tl".split()
# The round trip is used only where it measured as needed: in the ten languages with human references it dropped mostly
# correct entries for no gain (73.62 against 73.67), while these had 13-31% of entries come back meaning something else.
ROUND_TRIP_MIN = {"bo": 0.35, "ug": 0.25, "tl": 0.25, "ur": 0.25}
# Left out: the model writes Mongolian mostly in the traditional script (76%, the rest Cyrillic, some words mixed) and
# Kazakh in the Arabic script; a search for either almost always wants Cyrillic. 23% and 12% also failed the round trip.
LEFT_OUT = {"mn", "kk"}
ALIASES = [("i'm", "i am"), ("you're", "you are"), ("it's", "it is"), ("don't", "do not"), ("can't", "cannot"), ("what's", "what is"),
           ("where's", "where is"), ("let's", "let us"), ("i'll", "i will"), ("i'd like", "i would like"), ("doesn't", "does not"), ("isn't", "is not")]
def first(o):
    o = (o or "").strip()
    for sep in (" / ", "／", "/"):
        a = o.split(sep)
        if len(a) > 1 and all(x.strip() for x in a) and not (sep == "/" and len(a[1].strip()) < 4):    # "Amigo/a" is one word
            return a[0].strip()
    return o
def unglossed(o, text):
    """The translation without the explanation the model sometimes adds from the meaning note: "Whisky – ein kräftiger Geist,
    destilliert aus ...", "Mango: un frutto tropicale", "Caneca (copo grande com alça)". "Chéri(e)" keeps its ending."""
    if not re.search(r"[–—:(（-]", text):
        o = re.split(r"\s+[–—-]\s+|\s*[–—]\s*|:\s+|：", o)[0]
        o = re.sub(r"\s+[(（][^)）]*[)）]?\s*[.!]?$|（[^）]*）$", "", o)
    return o.strip(" ,;")
def wordy(o, text, lang):
    """A single word answered with a definition ("beri ungu gelap yang tumbuh di semak belukar" for blackberry)."""
    if len(text.split()) > 1: return False
    return len(o) > 10 if lang in ("zh", "ja") else len(o.split()) >= 4
def ok(o, text, lang):
    if not o or "\n" in o or len(o) > 6 * len(text) + 40: return False
    ws = o.split()
    if any(ws.count(w) >= 4 for w in set(ws)): return False              # a repetition loop
    if re.search(r"translat|explanation|background information", o, re.I): return False
    if lang in NONLATIN and not any(ord(c) > 0x2ff and c.isalpha() for c in o): return False
    return True
items = [l.rstrip("\n").split("\t") for f in ("items-final.tsv", "items-gap.tsv", "items-gap2.tsv") for l in open(W + f, encoding="utf-8")]
def load(*dirs):
    r = collections.defaultdict(dict)
    for d in dirs:
        for f in glob.glob(W + d + "/**/out-*.jsonl", recursive=True):
            r[f.split("out-")[-1].split(".")[0]].update({j["id"]: j["out"] for j in map(json.loads, open(f, encoding="utf-8"))})
    return r
noted, plain, retry = load("out", "out-gap", "out-gap2"), load("out-nonote"), load("out-same")
langs = sorted(l for l in noted if l not in LEFT_OUT)
same_n = {i: sum(key(noted[l].get(i) or "") == key(t) for l in LAT) for i, t, n, c in items}
st = collections.Counter()
def pick(i, t, n, c, lang, multi):
    a, b = noted[lang].get(i), plain[lang].get(i)
    use_note = bool(n) and (multi or len(t.split()) == 1 or c == "idiom" or i[0] == "g")
    o = unglossed(first(a if (use_note or not n) else (b or a)), t)
    if wordy(o, t, lang) and b and not multi:        # the note came back as a definition: the plain pass's word, when the definition holds it
        p = unglossed(first(b), t)
        if key(p) and key(p) != key(t) and f" {key(p)} " in f" {key(o)} ": o = p; st["definition replaced"] += 1     # else another meaning: dropped below
    if key(o) == key(t):
        if lang in NONLATIN: st["dropped same"] += 1; return None
        if not (n and use_note):
            r = retry[lang].get(i)
            if r: o = unglossed(first(r), t); st["retried"] += 1; st["retry changed it"] += key(o) != key(t)
            elif same_n[i] < 6: st["dropped same"] += 1; return None
    if not ok(o, t, lang): st["dropped odd"] += 1; return None
    if wordy(o, t, lang): st["dropped definition"] += 1; return None
    return o
by = collections.defaultdict(list)
for e in items: by[key(e[1])].append(e)
db = sqlite3.connect(W + "translate-table.sqlite"); db.execute("drop table if exists t")
db.execute("create table t (key text, lang text, n integer, out text, note text, primary key (key, lang, n)) without rowid")
bt = collections.defaultdict(list)
COS = json.load(open(W + "bt-cosine.json")) if os.path.exists(W + "bt-cosine.json") else {}      # lang -> "key<tab>translation" -> 0..1
LABEL = {tuple(l.rstrip("\n").split("\t")[:2]): l.rstrip("\n").split("\t")[2] for l in open(W + "labels.tsv", encoding="utf-8")} if os.path.exists(W + "labels.tsv") else {}
for k, es in by.items():
    groups = []                                    # one group per real meaning
    for e in es:
        for g in groups:
            if sum(key(first(noted[l].get(e[0]))) == key(first(noted[l].get(g[0][0]))) for l in langs) >= 0.4 * len(langs): g.append(e); break
        else: groups.append([e])
    multi = len(groups) >= 2
    also = {k, k.replace("'", "")}              # the same text as people also type it: no apostrophe, the long or short form
    for a, b in ALIASES:
        for x, y in ((a, b), (b, a)):
            if re.search(rf"(?:^| ){re.escape(x)}(?: |$)", k): also.add(re.sub(rf"(^| ){re.escape(x)}( |$)", rf"\g<1>{y}\g<2>", k))
    st["keys"] += 1; st["keys with 2+ meanings"] += multi
    for lang in langs:
        out, seen = [], set()
        meant = []                              # the note of each kept meaning, for the round-trip check
        for g in groups[:4]:
            i, t, n, c = next((e for e in g if e[2]), g[0]) if multi else g[0]
            o = pick(i, t, n, c, lang, multi)
            if not o and g is groups[0]: st["main meaning missing"] += multi; break      # "spring" with only the metal coil: the live model answers instead
            if o and key(o) not in seen: seen.add(key(o)); out.append((o, n if multi else "")); meant.append(next((e[2] for e in g if e[2]), ""))
        for j, (o, n) in enumerate(out): bt[lang].append(f"{k}|{j}\t{o}\t{meant[j]}\n")
        if COS and "--bt" not in sys.argv:         # the round trip: an entry whose English comes back meaning something else is dropped
            kept = [x for x in out if lang not in ROUND_TRIP_MIN or COS.get(lang, {}).get(f"{k}\t{x[0]}", 0.0) >= ROUND_TRIP_MIN[lang]]   # no score = not checked = out
            st["dropped by the round trip"] += len(out) - len(kept)
            out = kept if kept and kept[0] == out[0] else []
        out = [(o, LABEL.get((k, n), n)) for o, n in out]
        if len(out) == 1: out = [(out[0][0], "")]
        for j, (o, n) in enumerate(out):
            for kk in also:
                if kk == k or kk not in by: db.execute("insert or ignore into t values (?,?,?,?,?)", (kk, lang, j, o, n))
            st["rows"] += 1
db.execute(f"PRAGMA application_id = {TABLE_APP_ID}"); db.execute(f"PRAGMA user_version = {TABLE_FORMAT}")
db.commit(); db.execute("vacuum")
print(dict(st))
if "--bt" in sys.argv:
    os.makedirs(W + "bt1", exist_ok=True)
    for lang, ls in bt.items(): open(W + f"bt1/items-{lang}.tsv", "w", encoding="utf-8").write("".join(ls))
