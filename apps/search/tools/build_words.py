#!/usr/bin/env python3
"""Build words.sqlite, the definitions behind "define ephemeral" (serve/api/word_answers.py, SEARCH_WORDS).

    build_words.py build OEWN.xml.gz OUT.sqlite     prints what the file holds as JSON
    build_words.py check OUT.sqlite                 exit 1 with the problems

Source: Open English WordNet 2025, https://en-word.net/ (the file and its sha256 are pinned in build/release.toml,
[sources.oewn]; the build refuses another file). CC BY 4.0, built on Princeton WordNet 3.1: both credits travel in the
file's meta table. A new edition comes about once a year, so the source is downloaded once per edition, by hand or by
the release build, never on a timer and never by a box.

Kept: each word, its first pronunciation (the US one when marked), and up to SENSES definitions per part of speech in
WordNet's own order, unchanged. Left out: names (an entry with a capital letter: the card answers those), entries with
digits, examples and relations. Irregular forms ("ran") point at their word.
"""
import gzip
import hashlib
import json
import os
import re
import sqlite3
import sys
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "serve", "api"))
from word_answers import APP_ID, FORMAT, POS  # noqa: E402

SHA256 = "9ca6d1dcb75f822fdd66617f7d9da48142ace38dd544d6ad5e2feca1674ad3fe"
SENSES = 3
MIN_WORDS = 60_000
KEY = re.compile(r"[a-z][a-z' .-]*[a-z.]\Z")
CREDIT = ("Open English WordNet 2025, (c) 2019-present The Open English WordNet Team, CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/), "
          "https://en-word.net/. Derived from Princeton WordNet 3.1, (c) 2011 Princeton University, WordNet License. "
          "Changes: definitions, pronunciations, irregular forms, synonyms and opposites selected and stored in a new layout; their text is unchanged.")


# words WordNet marks as an insult, an obscenity or a slur are in no synonym list: there they would stand without that mark
INSULTS = {"disparagement", "obscenity", "ethnic slur", "slur"}


def related_rows(words, have, defs, members, similar, opposite, sense, marks) -> list:
    """related(key, body): body = JSON {"s": [[part of speech, the sense's definition, [synonyms]], ...], "o": [opposites]}; the
    opposites are those of the first sense that has any ("hot": cold, not "legal"). The synonyms of a
    sense are the other words of its synset, then (adjectives) those of the synsets WordNet calls similar."""
    syn_of = lambda x: sense[x][1] if x in sense else x                             # noqa: E731
    bad_syn = {a for a, b in marks if a not in sense and INSULTS & set(members.get(syn_of(b), ()))}
    bad_sense = {sense[a] for a, b in marks if a in sense and INSULTS & set(members.get(syn_of(b), ()))}
    ok = lambda w, s: w in have and s not in bad_syn and (w, s) not in bad_sense       # noqa: E731
    rows = []
    for w in sorted(have):
        out, opp = [], []
        main = sorted(words[w]["s"], key=lambda p: (-len(words[w]["s"][p]), "avnr".index(p)))       # as the definitions are ordered
        for pos in main:
            syns = words[w]["s"][pos]
            for n, s in enumerate(syns):
                if not ok(w, s):
                    continue
                got = [x for x in members.get(s, ()) if ok(x, s)]
                got += [x for t in (similar.get(s, ()) if pos == "a" else ()) for x in members.get(t, ()) if ok(x, t)]
                got = sorted((x for x in dict.fromkeys(got) if x.lower() != w.lower()), key=lambda x: " " in x)[:12]      # single words first
                if got:
                    out.append((main.index(pos), n, [pos, defs.get(s, ""), got]))
                anchors = [(w, s)] + ([(x, t) for t in similar.get(s, ()) for x in members.get(t, ())] if pos == "a" and not opposite.get((w, s)) else [])
                opp = opp or [sense[o][0] for a in anchors for o in opposite.get(a, ()) if o in sense and ok(*sense[o])]
        if out or opp:
            out.sort(key=lambda x: x[:2])
            rows.append((w, json.dumps({"s": [x[2] for x in out[:4]], "o": [x for x in dict.fromkeys(opp) if x != w][:8]}, ensure_ascii=False, separators=(",", ":"))))
    return rows


def build(src: str, dst: str, sha: str | None = SHA256) -> dict:
    if sha:
        with open(src, "rb") as f:
            got = hashlib.file_digest(f, "sha256").hexdigest()
        if got != sha:
            raise SystemExit(f"{src}: sha256 {got}, expected {sha} (the pinned edition)")
    words, forms, defs = {}, {}, {}
    members, similar, opposite, sense, marks = {}, {}, {}, {}, []      # for the synonym lists
    with gzip.open(src, "rb") as f:
        for _ev, el in ET.iterparse(f):
            if el.tag == "Synset":
                d = el.find("Definition")
                defs[el.get("id")] = " ".join((d.text or "").split()) if d is not None else ""
                for r in el.findall("SynsetRelation"):
                    if r.get("relType") == "similar":
                        similar.setdefault(el.get("id"), []).append(r.get("target"))
                    elif r.get("relType") == "exemplifies":
                        marks.append((el.get("id"), r.get("target")))
                el.clear()
            elif el.tag == "LexicalEntry":
                lemma = el.find("Lemma")
                w, pos = lemma.get("writtenForm"), {"s": "a"}.get(lemma.get("partOfSpeech"), lemma.get("partOfSpeech"))
                for s in el.findall("Sense"):
                    sense[s.get("id")] = (w, s.get("synset"))
                    members.setdefault(s.get("synset"), []).append(w)
                    for r in s.findall("SenseRelation"):
                        if r.get("relType") == "antonym":
                            opposite.setdefault((w, s.get("synset")), []).append(r.get("target"))
                        elif r.get("relType") == "exemplifies":
                            marks.append((s.get("id"), r.get("target")))
                if KEY.match(w) and pos in POS:
                    e = words.setdefault(w, {"p": "", "s": {}})
                    said = {p.get("variety"): p.text for p in lemma.findall("Pronunciation") if p.text}
                    e["p"] = e["p"] or said.get("US") or next(iter(said.values()), "")
                    e["s"].setdefault(pos, []).extend(s.get("synset") for s in el.findall("Sense"))
                    for x in el.findall("Form"):
                        x = (x.get("writtenForm") or "").lower()
                        if KEY.match(x):
                            forms.setdefault(x, w)
                el.clear()
    rows = []
    for w, e in sorted(words.items()):
        # the part of speech with the most senses first; on a tie adjective, verb, noun, adverb
        order = sorted(e["s"], key=lambda p: (-len(e["s"][p]), "avnr".index(p)))
        senses = [[p, [defs[s] for s in e["s"][p] if defs.get(s)][:SENSES]] for p in order]
        senses = [x for x in senses if x[1]]
        if senses:
            rows.append((w, json.dumps({"w": w, "p": e["p"], "s": senses}, ensure_ascii=False, separators=(",", ":"))))
    have = {w for w, _ in rows}
    related = related_rows(words, have, defs, members, similar, opposite, sense, marks)
    part = dst + ".part"
    if os.path.exists(part):
        os.remove(part)
    db = sqlite3.connect(part)
    db.executescript(f"""PRAGMA application_id = {APP_ID}; PRAGMA user_version = {FORMAT};
CREATE TABLE words (key TEXT PRIMARY KEY, body TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE forms (form TEXT PRIMARY KEY, key TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE related (key TEXT PRIMARY KEY, body TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;""")
    db.executemany("INSERT INTO words VALUES (?, ?)", rows)
    db.executemany("INSERT INTO forms VALUES (?, ?)", sorted((f, w) for f, w in forms.items() if f not in have and w in have))
    db.executemany("INSERT INTO related VALUES (?, ?)", related)
    db.executemany("INSERT INTO meta VALUES (?, ?)", [("credit", CREDIT), ("edition", "2025"), ("source_sha256", sha or "")])
    db.commit()
    db.execute("VACUUM")
    db.close()
    os.replace(part, dst)
    return {"words": len(rows), "related": len(related), "bytes": os.path.getsize(dst)}


def check(path: str, floor: int = MIN_WORDS) -> list:
    if not os.path.isfile(path):
        return ["no such file"]
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    errs = []
    if db.execute("PRAGMA application_id").fetchone()[0] != APP_ID or db.execute("PRAGMA user_version").fetchone()[0] != FORMAT:
        return ["not a words file of this format"]
    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        errs.append("SQLite integrity check failed")
    n = db.execute("SELECT count(*) FROM words").fetchone()[0]
    if n < floor:
        errs.append(f"{n} words, expected at least {floor}")
    credit = db.execute("SELECT value FROM meta WHERE key = 'credit'").fetchone()
    if not credit or "Open English WordNet" not in credit[0] or "Princeton" not in credit[0]:
        errs.append("the credits are missing")
    if db.execute("SELECT count(*) FROM forms WHERE key NOT IN (SELECT key FROM words)").fetchone()[0]:
        errs.append("a form points at no word")
    return errs


def main(argv) -> int:
    if len(argv) == 4 and argv[1] == "build":
        print(json.dumps(build(argv[2], argv[3])))
        argv = [argv[0], "check", argv[3]]
    if len(argv) == 3 and argv[1] == "check":
        errs = check(argv[2])
        for e in errs:
            print(f"{argv[2]}: {e}", file=sys.stderr)
        return 1 if errs else 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
