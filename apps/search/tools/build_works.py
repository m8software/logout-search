#!/usr/bin/env python3
"""Build works.sqlite, a person's films and albums (serve/api/works_answers.py, SEARCH_WORKS).

    build_works.py build WEEK_DIR OUT.sqlite [--words words.sqlite]     prints what the file holds as JSON
    build_works.py check OUT.sqlite                                     exit 1 with the problems

Source: Wikidata (CC0), from a week that twin/wiki-weekly.sh has already prepared (WEEK_DIR, with its DONE file): articles.tsv, P57
director, P161 cast, P175 performer, the film and album classes with their year, and the number of Wikipedias that have each article.
Nothing is fetched here. facts.sqlite is not the source: it keeps 8 cast names a film, which would lose 32 of Tom Hanks's 77.
--words marks the people whose one-word name is an English word ("Rain", "Common"), so "movies with rain" is not taken for a name.
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import urllib.parse

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "serve", "api"))
from works_answers import APP_ID, CLEAR, FORMAT, norm, shown  # noqa: E402

MIN = {"films": 120_000, "albums": 90_000, "people": 100_000}        # 2026-12-04: a file far below these is a partial week
SURNAME_FAME = 200
_Q = re.compile(r"^<http://www\.wikidata\.org/entity/Q(\d+)>$")
ROLES = {"P57": ("director", "film"), "P161": ("cast", "film"), "P175": ("album", "album")}


def q(v: str):
    m = _Q.match(v.strip())
    return int(m.group(1)) if m else None


def rows(path: str):
    with open(path, encoding="utf-8") as f:
        next(f)
        for line in f:
            yield line.rstrip("\n").split("\t")


def title_of(v: str) -> str:
    return urllib.parse.unquote(v.strip().strip("<>").split("/wiki/", 1)[-1]).replace("_", " ")


def build(week: str, out: str, words: str | None, floor: dict = MIN) -> dict:
    if not os.path.exists(os.path.join(week, "DONE")):
        sys.exit(f"{week}: no DONE file, the week is not prepared")
    facts = os.path.join(week, "facts")
    day = json.load(open(os.path.join(week, "weekly.json"), encoding="utf-8"))["day"]
    works, credits = {}, set()                                        # id -> (kind, year)
    for kind in ("film", "album"):
        for p in rows(os.path.join(facts, f"list-{kind}.tsv")):
            i, y = q(p[0]), re.search(r"\d{4}", p[1]) if len(p) > 1 else None
            if i and y and 1850 <= int(y.group()) <= 2100:
                works.setdefault(i, (kind, int(y.group())))
    for prop, (role, kind) in ROLES.items():
        for p in rows(os.path.join(facts, f"{prop}.tsv")):
            w, who = q(p[0]), q(p[1]) if len(p) > 1 else None
            if w and who and works.get(w, ("",))[0] == kind and not p[-1].rstrip(">").endswith("DeprecatedRank"):
                credits.add((who, role, w))                            # a set: the same pair twice (two statements) is one credit
    need = {w for _a, _r, w in credits} | {a for a, _r, _w in credits}
    title = {}
    for p in rows(os.path.join(facts, "articles.tsv")):
        i = q(p[0])
        if i in need and len(p) > 1:
            title[i] = title_of(p[1])
    credits = {c for c in credits if c[0] in title and c[2] in title}
    want = {title[w] for _a, _r, w in credits}
    fame = {}
    for p in rows(os.path.join(week, "sitelinks.tsv")):
        t = title_of(p[0])
        if t in want:
            fame[t] = int(p[1])
    english = set()
    if words:
        english = {r[0] for r in sqlite3.connect(f"file:{words}?mode=ro", uri=True).execute("SELECT key FROM words")}
    made, people = sorted({w for _a, _r, w in credits}), sorted({a for a, _r, _w in credits})
    part = out + ".part"
    if os.path.exists(part):
        os.unlink(part)
    db = sqlite3.connect(part)
    db.executescript(f"""PRAGMA application_id = {APP_ID}; PRAGMA user_version = {FORMAT};
CREATE TABLE people (id INTEGER PRIMARY KEY, title TEXT NOT NULL, key TEXT NOT NULL, word INTEGER NOT NULL);
CREATE TABLE works (id INTEGER PRIMARY KEY, title TEXT NOT NULL, kind TEXT NOT NULL, year INTEGER NOT NULL, fame INTEGER NOT NULL);
CREATE TABLE credits (person INTEGER NOT NULL, role TEXT NOT NULL, work INTEGER NOT NULL, PRIMARY KEY (person, role, work)) WITHOUT ROWID;
CREATE TABLE surnames (key TEXT PRIMARY KEY, id INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;""")
    keys = {i: norm(shown(title[i])) for i in people}
    db.executemany("INSERT INTO people VALUES (?, ?, ?, ?)", ((i, title[i], keys[i], int(keys[i] in english)) for i in people))
    db.executemany("INSERT INTO works VALUES (?, ?, ?, ?, ?)", ((w, title[w], *works[w], fame.get(title[w], 1)) for w in made))
    db.executemany("INSERT INTO credits VALUES (?, ?, ?)", sorted(credits))
    db.execute("CREATE INDEX people_key ON people (key)")
    total, last = {}, {}
    for a, role, w in credits:
        if role == "director":
            total[a] = total.get(a, 0) + fame.get(title[w], 1)
    for a, n in total.items():
        k = keys[a].split()
        if len(k) > 1 and len(k[-1]) > 3 and k[-1] not in english:
            last.setdefault(k[-1], []).append((n, a))
    for k, found in last.items():
        found.sort(reverse=True)
        if found[0][0] >= SURNAME_FAME and (len(found) == 1 or found[0][0] >= CLEAR * found[1][0]):
            db.execute("INSERT INTO surnames VALUES (?, ?)", (k, found[0][1]))
    db.executemany("INSERT INTO meta VALUES (?, ?)", (("day", day), ("source", "Wikidata, https://www.wikidata.org"), ("licence", "CC0 1.0")))
    db.commit()
    db.execute("VACUUM")
    db.close()
    bad = check(part, floor)
    if bad:
        sys.exit("\n".join(bad))
    os.replace(part, out)
    return {"day": day, **counts(out), "bytes": os.path.getsize(out)}


def counts(path: str) -> dict:
    one = lambda s: sqlite3.connect(f"file:{path}?mode=ro", uri=True).execute(s).fetchone()[0]      # noqa: E731
    return {"films": one("SELECT count(*) FROM works WHERE kind = 'film'"), "albums": one("SELECT count(*) FROM works WHERE kind = 'album'"),
            "people": one("SELECT count(*) FROM people"), "credits": one("SELECT count(*) FROM credits"), "surnames": one("SELECT count(*) FROM surnames")}


def check(path: str, floor: dict = MIN) -> list[str]:
    have = counts(path)
    return [f"{k}: {have[k]:,}, expected at least {n:,}" for k, n in floor.items() if have[k] < n]


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("week")
    b.add_argument("out")
    b.add_argument("--words")
    sub.add_parser("check").add_argument("out")
    a = ap.parse_args()
    if a.cmd == "build":
        print(json.dumps(build(a.week, a.out, a.words)))
    else:
        problems = check(a.out)
        print("\n".join(problems) or "ok")
        sys.exit(1 if problems else 0)
