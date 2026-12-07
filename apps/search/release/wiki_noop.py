"""The no-op filter of the daily (phase 3, stage A, step 8; idea I5; design section 5).

wikidelta.py passes a page when any field the text index holds changed (title, headings, lead, infobox) or its aliases did. Measured
2026-11-26: for 70 to 81 percent of those, the rows the release keeps for the page (registry title, card lead, names, aliases) come
out exactly as they are already, because only the headings, the infobox or the lead past the 1000 characters a card keeps moved. Those
pages need the text index (its body holds the headings and the infobox) but nothing else: no embedding (the vector reads the title and the
first 600 characters of the lead), no registry, card, names, alias or trigram write, and so no row in the change set.

classify() finds them by comparing what the daily WOULD write with what the previous release holds, row by row: the registry title, the card's
lead (the first CARD_LEAD_CHARS characters), the names rows of kinds title and alias with their flags (a base-built row with flags the daily
does not write is a difference, so a page whose rows the daily would change is never filtered), and the aliases table when the release has
one. A page it cannot compare (no registry row: a new page) is not a no-op. write_filtered() writes a copy of the delta folder in which such
rows have the op `text_only`: wiki_ivf_delta.changed_rows leaves them out of the embedding and the vector merge keeps their old vectors,
wiki_daily's registry writer skips them, wiki_text_delta.py indexes them like any other row (it reads every op).

What it cannot do: drop a page from the TEXT index. The old headings and infobox are not in the release (the index stores nothing), so
"identical in every indexed field" cannot be proven here; wikidelta's own hash of those fields is what drops such pages upstream.
Standard library only; the caller passes the daily's own functions (article_names, pg_lower) so there is one home for the rules."""
from __future__ import annotations

import gzip
import json
import os
import shutil
import sqlite3
import zlib

OP = "text_only"


def read_rows(changed_gz: str):
    """(line, op, page_id, title, lead, aliases) of every row of a changed.tsv.gz (columns: op, page id, rev id, title, headings, lead, infobox, aliases)."""
    import wikidelta as wd
    with gzip.open(changed_gz, "rt", encoding="utf-8", newline="") as f:
        for line in f:
            p = line.rstrip("\n").split("\t")
            yield line, p[0], int(p[1]), wd.unescape(p[3]) or "", wd.unescape(p[5]) or "", wd.unescape(p[7]) or ""


def classify(prev_release: str, changed_gz: str, article_names, pg_lower, kinds: tuple, lead_chars: int) -> dict:
    """{"text_only": set of page ids, "candidates": n, "reasons": {why a candidate is not a no-op: n}}. Reads the previous release's registry,
    cards, names and aliases tables read-only."""
    cand = {}
    for _line, op, pid, title, lead, aliases in read_rows(changed_gz):
        if op == "change":
            cand[pid] = (title, lead[:lead_chars], aliases)
    out = {"text_only": set(), "candidates": len(cand), "reasons": {}}
    if not cand:
        return out
    reg = sqlite3.connect(f"file:{os.path.join(prev_release, 'registry.sqlite')}?mode=ro", uri=True)
    meta = dict(reg.execute("SELECT key, value FROM meta")) if reg.execute("SELECT 1 FROM sqlite_master WHERE name = 'meta'").fetchone() else {}
    shift = int(meta.get("type_shift", 28))
    by_pid = {}
    for did, ext, title in reg.execute("SELECT doc_id, ext, title FROM registry WHERE doc_id >= ? AND doc_id < ?", (1 << shift, 2 << shift)):
        if ext in cand:
            by_pid[ext] = (did, title)
    reg.close()
    why = out["reasons"]

    def no(reason):
        why[reason] = why.get(reason, 0) + 1
    live = {}
    for pid, (title, lead, aliases) in cand.items():
        if pid not in by_pid:
            no("no registry row")
        elif by_pid[pid][1] != title:
            no("title")
        else:
            live[by_pid[pid][0]] = (pid, title, lead, aliases)
    if not live:
        return out
    db = sqlite3.connect(f"file:{os.path.join(prev_release, 'lookup.sqlite')}?mode=ro", uri=True)
    tabs = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    db.execute("CREATE TEMP TABLE upd (doc_id INTEGER PRIMARY KEY)")
    db.executemany("INSERT INTO upd VALUES (?)", ((d,) for d in live))
    ok = set(live)
    if "cards" in tabs:
        for did, c in db.execute("SELECT c.doc_id, c.c FROM cards c JOIN upd ON upd.doc_id = c.doc_id"):
            try:
                have = json.loads(zlib.decompress(c) if isinstance(c, bytes) else c).get("l")
            except (zlib.error, ValueError):
                have = None
            if have != live[did][2]:
                ok.discard(did)
                no("card lead")
        for did in ok.copy():
            if not db.execute("SELECT 1 FROM cards WHERE doc_id = ?", (did,)).fetchone():
                ok.discard(did)
                no("no card")
    else:
        ok.clear()
        no("release has no cards table")
    if "names" in tabs and ok:
        have: dict = {}
        ph = ",".join("?" * len(kinds))
        for name, kind, did, flags in db.execute(f"SELECT n.name, n.kind, n.doc_id, n.flags FROM names n JOIN upd ON upd.doc_id = n.doc_id WHERE n.kind IN ({ph})", kinds):
            have.setdefault(did, set()).add((name, kind, flags))
        for did in ok.copy():
            _pid, title, _lead, aliases = live[did]
            want = {(n, k, 0) for n, k in article_names(title, aliases)}
            if have.get(did, set()) != want:
                ok.discard(did)
                no("names rows")
    elif "names" not in tabs:
        ok.clear()
        no("release has no names table")
    if "aliases" in tabs and ok:
        have_a: dict = {}
        for al, did in db.execute("SELECT a.alias, a.doc_id FROM aliases a JOIN upd ON upd.doc_id = a.doc_id"):
            have_a.setdefault(did, set()).add(al)
        for did in ok.copy():
            _pid, _t, _l, aliases = live[did]
            want_a = {pg_lower(al) for al in (x.strip() for x in aliases.split(" | ")) if al}
            if have_a.get(did, set()) != want_a:
                ok.discard(did)
                no("aliases rows")
    db.close()
    out["text_only"] = {live[d][0] for d in ok}
    return out


def write_filtered(delta_dir: str, out_dir: str, text_only: set) -> dict:
    """A copy of the delta folder with the op of every text-only row set to `text_only`. Every other file is copied as it is."""
    os.makedirs(out_dir, exist_ok=True)
    for f in os.listdir(delta_dir):
        if f != "changed.tsv.gz":
            src = os.path.join(delta_dir, f)
            if os.path.isfile(src):
                shutil.copyfile(src, os.path.join(out_dir, f))
    n = 0
    tmp = os.path.join(out_dir, "changed.tsv.gz.part")
    with gzip.open(os.path.join(delta_dir, "changed.tsv.gz"), "rt", encoding="utf-8", newline="") as fi, gzip.open(tmp, "wt", encoding="utf-8", newline="") as fo:
        for line in fi:
            p = line.split("\t", 2)
            if p[0] == "change" and len(p) > 2 and int(p[1]) in text_only:
                line = OP + "\t" + p[1] + "\t" + p[2]
                n += 1
            fo.write(line)
    os.replace(tmp, os.path.join(out_dir, "changed.tsv.gz"))
    return {"rewritten": n}
