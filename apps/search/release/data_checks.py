#!/usr/bin/env python3
"""The data checks every release passes, whoever built it: the full release builder and the daily job call this.

    data_checks.py run REL [--previous PREV_REL] [--unchanged TYPE,TYPE,...]

  1. sqlguard   every SQLite file of REL (release_v1.sqlguard_file: refused tables and columns, WDC rows, free pages, version stamp)
  2. regdiff    with --previous: the registry against the previous release's (release/regdiff.py): no id reused from the old
                tombstones, and the rows of every --unchanged type identical
  3. check      release_v1 check REL --tranco-free (manifest, sizes, formats, no Tranco-derived field, no internal word)
  4. names      a sample of the wiki articles has its names rows (kind 1 title as written, kind 2 title key)
  5. related    no card names a related article the registry has no row for (the daily left them, the engine answered 503)
  6. refs       every other stored id that points at another row (REFERENCES below, the cards' JSON, the vector ids, the text index
                count): one problem per reference with a dangling value, naming the table, the column and the first values

    data_checks.py refs REL            only check 6 (and 5), read-only, one JSON line per reference: what the release holds today

Prints one JSON line; exit 1 when any problem is found, 2 when it cannot run. The full builder's stages call the same three
functions per stage (release.toml checks); the daily job calls this once on the assembled folder, before the folder becomes
the release. The types a daily release may move are DAILY_UNCHANGED (only Wikipedia articles change in a day).
"""
from __future__ import annotations

import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "importer"))
sys.path.insert(0, os.path.join(HERE, "..", "serve", "api"))

DAILY_UNCHANGED = ("site", "page", "place", "account", "youtube", "stock", "link")   # the registry rows a day may not touch
SKIP = ("stage.sqlite",)


def sqlite_files(rel: str) -> list[str]:
    found = []
    for root, _dirs, files in os.walk(rel):
        for f in sorted(files):
            if f.endswith(".sqlite") and f not in SKIP:
                found.append(os.path.join(root, f))
    return sorted(found)


NAMES_SAMPLE_MOD = 997      # one wiki article in 997 (about 6,800 of 6.8 M)
NAMES_MAX_MISSING = 0.01    # more than this share of the sample missing a names row is damage, not an edge case in a title's characters


def names_problems(rel: str) -> list[str]:
    """The names rows must match the registry (rc16, w20261122 and w20261123 shipped with kind 1 lower-cased and the title key (kind 2)
    gone for every article the daily update touched: "amazon" had no card, 44 of 90 golden rows failed). Samples the wiki articles of
    registry.sqlite and looks for kind 1 = the title as written and kind 2 = the title's key (lower-case letters and digits only; a
    title with unusual characters can differ, so a small share is allowed). Skipped when there is no lookup.sqlite or no names table."""
    import sqlite3
    lp, rp = os.path.join(rel, "lookup.sqlite"), os.path.join(rel, "registry.sqlite")
    if not (os.path.isfile(lp) and os.path.isfile(rp)):
        return []
    db = sqlite3.connect(f"file:{lp}?mode=ro", uri=True)
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'names'").fetchone():
            return []
        db.execute("ATTACH ? AS r", (f"file:{rp}?mode=ro",))
        meta = dict(db.execute("SELECT key, value FROM r.meta"))
        lo, hi = 1 << int(meta.get("type_shift", 28)), 2 << int(meta.get("type_shift", 28))
        sample = db.execute("SELECT doc_id, title FROM r.registry WHERE doc_id >= ? AND doc_id < ? AND doc_id % ? = 0 AND title <> ''",
                            (lo, hi, NAMES_SAMPLE_MOD)).fetchall()
        has = lambda name, kind, d: db.execute("SELECT 1 FROM names WHERE name = ? AND kind = ? AND doc_id = ? LIMIT 1", (name, kind, d)).fetchone()  # noqa: E731
        no1 = [t for d, t in sample if not has(t, 1, d)]
        no2 = [t for d, t in sample if (k := "".join(c for c in t.lower() if c.isalnum())) and not has(k, 2, d)]
    finally:
        db.close()
    out = []
    for kind, miss in ((1, no1), (2, no2)):
        if sample and len(miss) / len(sample) > NAMES_MAX_MISSING:
            out.append(f"names: {len(miss)} of {len(sample)} sampled wiki articles have no kind-{kind} names row ({miss[:3]}): "
                       "the card and exact-name tiers cannot find them")
    return out


# ---------------------------------------------------------------------------------------------------------------------------------
# 6. referential checks. Every stored id of a release that points at another row, as (file, table, column, target):
#    target "registry"  the column holds a registry doc_id: a row of registry.sqlite has to exist (a deleted or redirected article is
#                       removed from the registry and tombstoned, and a daily has to take every row that names it with it)
#    target "T.c"       the column holds a key of table T (column c) of the same file
#    "nullable"         NULL means "none" and is not a reference
# The same list is the inventory of what a release stores: a new column that names another row belongs in it.
REFERENCES = [
    # lookup.sqlite: one row per article / account / site / ..., all keyed by the registry's doc_id
    ("lookup.sqlite", "cards", "doc_id", "registry"),
    ("lookup.sqlite", "accounts", "doc_id", "registry"),
    ("lookup.sqlite", "accounts", "wiki", "registry"),            # the article an account belongs to
    ("lookup.sqlite", "sites", "doc_id", "registry"),
    ("lookup.sqlite", "sites", "domain", "dict.id"),
    ("lookup.sqlite", "links", "doc_id", "registry"),
    ("lookup.sqlite", "youtube", "doc_id", "registry"),
    ("lookup.sqlite", "youtube", "wiki", "registry"),
    ("lookup.sqlite", "stocks", "doc_id", "registry"),
    ("lookup.sqlite", "stocks", "exchange", "dict.id"),
    ("lookup.sqlite", "suggest_items", "doc_id", "registry"),
    ("lookup.sqlite", "suggest_items", "wiki", "registry"),       # the article a non-article item names
    ("lookup.sqlite", "suggest_items", "kind", "dict.id"),
    ("lookup.sqlite", "suggest_keys", "doc_id", "registry"),
    ("lookup.sqlite", "names", "doc_id", "registry"),
    ("lookup.sqlite", "wiki_trgm_docsize", "id", "registry"),     # the trigram indexes are keyed by doc_id (contentless FTS5: the rowid is the doc)
    ("lookup.sqlite", "label_trgm_docsize", "id", "registry"),
    # facts.sqlite
    ("facts.sqlite", "facts", "doc_id", "registry"),
    ("facts.sqlite", "facts", "vdoc", "registry"),                # the article a fact's value names
    ("facts.sqlite", "facts", "pid", "props.pid"),
    ("facts.sqlite", "templates", "pid", "props.pid"),
    ("facts.sqlite", "lists", "doc_id", "registry"),
    ("facts.sqlite", "lists", "cls", "list_classes.cls"),
    # one table per file
    ("pictures.sqlite", "pictures", "doc_id", "registry"),
    ("places-osm.sqlite", "places", "doc_id", "registry"),
    ("places-overture.sqlite", "places", "doc_id", "registry"),
    ("places-osm.sqlite", "place_names_docsize", "id", "places.pid"),
    ("places-overture.sqlite", "place_names_docsize", "id", "places.pid"),
    ("hours-web.sqlite", "hours_web", "doc_id", "registry"),
    ("anchor-phrases.sqlite", "anchor_phrase", "doc_id", "registry"),
    # kinds.sqlite
    ("kinds.sqlite", "kind_members", "doc_id", "registry"),
    ("kinds.sqlite", "kind_members", "kid", "kind_keys.id"),
    ("kinds.sqlite", "kind_key_words", "kid", "kind_keys.id"),
    ("kinds.sqlite", "kind_vecs", "kid", "kind_keys.id"),
    ("kinds.sqlite", "kind_docs", "doc_id", "registry"),
    ("kinds.sqlite", "kind_docs_fts_docsize", "id", "kind_docs.doc_id"),
    # registry.sqlite itself
    ("registry.sqlite", "authors", "doc_id", "registry"),
    ("registry.sqlite", "registry", "host_id", "hosts.id"),
]
REF_SAMPLE = 5          # values named per finding
# References that tolerate dangling values, each with a reason. Every other reference fails the daily at one dangling value.
# The daily purges the five that were dangling in w20261126 (wiki_daily.purge_dangling_refs) and the engine reads none of them as an error.
# vectors/pages-ivf is different: the index is FROZEN (data_classes.py), its ids.i32 is positional with codes.u8 and offsets.i64, and a daily does not touch
# page rows, so its dangling count can only stay at what the last rebuild left: 1,138 of 2,943,105 (measured on w20261126). The engine skips them
# (search_api._page_url gives None for a doc with no registry row, stage_base.sem_page_rows drops it). A rebuild of the index is what removes them.
# REF_CEILING: name -> the most dangling values the release may hold; above it the reference is a problem, at or under it a warning.
REF_CEILING = {"vectors.pages-ivf.ids": 1138}


def ref_name(file: str, table: str, col: str) -> str:
    return f"{file.removesuffix('.sqlite')}.{table}.{col}"


def _has_table(db, name: str, schema: str = "main") -> bool:
    return bool(db.execute(f"SELECT 1 FROM {schema}.sqlite_master WHERE name = ? AND type IN ('table', 'view')", (name,)).fetchone())


def _has_col(db, table: str, col: str) -> bool:
    return any(r[1] == col for r in db.execute(f"PRAGMA main.table_info({table})"))


def _registry_table(rel: str):
    """-> the registry's rows table name inside registry.sqlite: "registry", or "doc" in the stand-in a fixture uses; None when there is no file."""
    import sqlite3
    rp = os.path.join(rel, "registry.sqlite")
    if not os.path.isfile(rp):
        return None
    db = sqlite3.connect(f"file:{rp}?mode=ro", uri=True)
    try:
        return "registry" if _has_table(db, "registry") else ("doc" if _has_table(db, "doc") else None)
    finally:
        db.close()


def _open_with_registry(rel: str, file: str):
    import sqlite3
    path = os.path.join(rel, file)
    if not os.path.isfile(path):
        return None
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    db.execute("ATTACH ? AS r", (f"file:{os.path.join(rel, 'registry.sqlite')}?mode=ro",))
    return db


def _dangling_column(db, table: str, col: str, target: str, reg: str) -> dict | None:
    """-> {"dangling": rows, "sample": [first values]} for table.col against target, or None when the table or column is not in this release."""
    if not _has_table(db, table) or not _has_col(db, table, col):
        return None
    if target == "registry":
        tgt_t, tgt_c = f"r.{reg}", "doc_id"
    else:
        tgt_t, tgt_c = target.split(".")
        if not _has_table(db, tgt_t):
            return None
    n, sample = 0, []
    for (v,) in db.execute(f"SELECT t.{col} FROM main.{table} AS t WHERE t.{col} IS NOT NULL "
                           f"AND NOT EXISTS (SELECT 1 FROM {tgt_t} WHERE {tgt_c} = t.{col})"):
        n += 1
        if len(sample) < REF_SAMPLE:
            sample.append(v)
    return {"dangling": n, "sample": sample}


def _dead_ids(db, ids, target_sql: str) -> set:
    """The ids of `ids` that `target_sql` (a SELECT of existing ids) does not hold; db is a connection (a temp table is made on it, nothing is written to its file)."""
    db.execute("CREATE TEMP TABLE IF NOT EXISTS _ids (id INTEGER PRIMARY KEY)")
    db.execute("DELETE FROM _ids")
    db.executemany("INSERT OR IGNORE INTO _ids VALUES (?)", ((i,) for i in ids))
    return {i for (i,) in db.execute(f"SELECT id FROM _ids WHERE id NOT IN ({target_sql})")}


CARD_FIELDS = ("r", "p", "site", "dict")


def scan_cards(rel: str, dead: dict | None = None) -> dict:
    """One pass over the cards of lookup.sqlite, the ids a card's JSON holds (tools/sqlite_lookups/build.py, cards):
    "r" related article doc_ids, "p" account doc_ids, "o" = [url, box dict id, the article's site doc_id], "f" = [[fact dict id, value, unit dict id, prec, at], ...].
    dead None: -> {"r": {ids}, "p": {ids}, "site": {ids}, "dict": {ids}}, the DISTINCT ids of each kind (a few MB, not a list per card: 6.8 M cards);
    dead {field: ids}: -> {field: {card: [the ids of that card that are in dead[field]]}}, the second pass, which only has something to keep for the cards
    that name a dead id. {} without a cards table."""
    import sqlite3
    import zlib
    lp = os.path.join(rel, "lookup.sqlite")
    if not os.path.isfile(lp):
        return {}
    db = sqlite3.connect(f"file:{lp}?mode=ro", uri=True)
    seen: dict = {f: set() for f in CARD_FIELDS}
    hits: dict = {f: {} for f in CARD_FIELDS}
    try:
        if not _has_table(db, "cards"):
            return {}
        for did, blob in db.execute("SELECT doc_id, c FROM cards"):
            raw = zlib.decompress(blob) if isinstance(blob, bytes) else blob.encode()
            if b'"r"' not in raw and b'"p"' not in raw and b'"o"' not in raw and b'"f"' not in raw:
                continue
            c = json.loads(raw)
            got = {"r": c.get("r") or (), "p": c.get("p") or (), "site": (), "dict": []}
            o = c.get("o")
            if o:
                got["site"] = [o[2]] if len(o) > 2 and o[2] is not None else ()
                got["dict"] = [o[1]] if len(o) > 1 and o[1] is not None else []
            for f in c.get("f") or ():
                got["dict"] += [x for x in (f[0], f[2] if len(f) > 2 else None) if x is not None]
            for field, ids in got.items():
                if not ids:
                    continue
                if dead is None:
                    seen[field].update(ids)
                else:
                    mine = [i for i in ids if i in dead[field]]
                    if mine:
                        hits[field][did] = mine
    finally:
        db.close()
    return seen if dead is None else hits


def _dead_card_ids(rel: str, seen: dict, reg: str) -> dict:
    """{field: the ids of seen[field] that do not exist}: doc_ids against the registry, the "dict" ids against lookup.sqlite's dict."""
    db = _open_with_registry(rel, "lookup.sqlite")
    try:
        return {f: (_dead_ids(db, seen[f], "SELECT id FROM main.dict" if f == "dict" else f"SELECT doc_id FROM r.{reg}") if seen.get(f) else set()) for f in CARD_FIELDS}
    finally:
        db.close()


def dangling_related(rel: str) -> dict:
    """{card doc_id: [related doc_ids the registry does not have]} for the cards of REL whose "r" list (the "readers also open" articles,
    tools/sqlite_lookups/build.py c_rel) names a page the registry has no row for: the daily tombstones a deleted or redirected article and removes
    its registry row and its card, and no other card is looked at, so the cards that named it keep naming it (1,418 cards of the
    w20261126 release, none in the rc16 base build, whose c_rel joins the existing articles). The engine answered 503 for every name whose
    article had such a card ("indonesia", "gym bag", about 6% of the searched names): ReleaseLookups.related() gives (None, None) for the id.
    Empty when there is no lookup.sqlite or no cards table. Read-only. Two passes over the cards when something is dangling, one when not."""
    reg = _registry_table(rel)
    if reg is None:
        return {}
    seen = scan_cards(rel)
    if not seen:
        return {}
    dead = _dead_card_ids(rel, seen, reg)
    return scan_cards(rel, {"r": dead["r"]})["r"] if dead["r"] else {}


def related_problems(rel: str) -> list[str]:
    """data check: no card names a related article the registry does not have (dangling_related)."""
    bad = dangling_related(rel)
    if not bad:
        return []
    ids = sorted({i for v in bad.values() for i in v})
    return [f"related: {len(bad)} cards name {len(ids)} related articles the registry has no row for (first ids {ids[:3]}; first cards {sorted(bad)[:3]}): "
            "a search for one of those articles would answer 503 on an engine that does not skip the row; wiki_daily.purge_dangling_related removes them"]


def _vector_ids(rel: str, reg: str) -> dict:
    """The ids of the two semantic indexes (vectors/*/ids.i32, int32) against the registry: {name: {"dangling", "sample", "rows"}}.
    vectors/ivf holds Wikipedia PAGE ids (ReleaseLookups.pid_map: the registry keeps them in `ext` for the wiki rows), vectors/pages-ivf holds registry doc_ids."""
    import sqlite3
    from array import array
    out: dict = {}
    rp = os.path.join(rel, "registry.sqlite")
    for sub, target in (("ivf", "SELECT ext FROM main.{reg} WHERE doc_id >= {lo} AND doc_id < {hi}"), ("pages-ivf", "SELECT doc_id FROM main.{reg}")):
        p = os.path.join(rel, "vectors", sub, "ids.i32")
        if not os.path.isfile(p):
            continue
        ids = array("i")
        with open(p, "rb") as fh:
            ids.frombytes(fh.read())
        if sys.byteorder == "big":
            ids.byteswap()
        db = sqlite3.connect(f"file:{rp}?mode=ro", uri=True)
        try:
            shift = int(dict(db.execute("SELECT key, value FROM meta")).get("type_shift", 28))
            dead = sorted(_dead_ids(db, ids, target.format(reg=reg, lo=1 << shift, hi=2 << shift)))
        finally:
            db.close()
        out[f"vectors.{sub}.ids"] = {"dangling": len(dead), "sample": dead[:REF_SAMPLE], "rows": len(ids)}
    return out


def _tombstones_in_registry(rel: str, reg: str) -> dict | None:
    import sqlite3
    rp = os.path.join(rel, "registry.sqlite")
    db = sqlite3.connect(f"file:{rp}?mode=ro", uri=True)
    try:
        if not _has_table(db, "tombstones"):
            return None
        rows = [d for (d,) in db.execute(f"SELECT t.doc_id FROM tombstones t WHERE EXISTS (SELECT 1 FROM {reg} r WHERE r.doc_id = t.doc_id)")]
    finally:
        db.close()
    return {"dangling": len(rows), "sample": rows[:REF_SAMPLE]}


def _text_index_count(rel: str, reg: str) -> dict | None:
    """The documents of text/wiki (Tantivy, the doc_id field) against the registry's wiki rows: a document of a deleted article, or an article with no document,
    shows as a count that differs. None when the index is not in the release (a fixture); a "skipped" entry when Tantivy cannot be imported here."""
    import sqlite3
    path = os.path.join(rel, "text", "wiki")
    if not os.path.isdir(path):
        return None
    try:
        import tantivy
    except ImportError:
        return {"dangling": 0, "sample": [], "skipped": "tantivy cannot be imported here: the text index count was NOT checked"}
    db = sqlite3.connect(f"file:{os.path.join(rel, 'registry.sqlite')}?mode=ro", uri=True)
    try:
        shift = int(dict(db.execute("SELECT key, value FROM meta")).get("type_shift", 28))
        n_reg = db.execute(f"SELECT count(*) FROM {reg} WHERE doc_id >= ? AND doc_id < ?", (1 << shift, 2 << shift)).fetchone()[0]
    finally:
        db.close()
    idx = tantivy.Index.open(path)
    n_idx = idx.searcher().num_docs
    return {"dangling": abs(n_idx - n_reg), "sample": [], "index_docs": n_idx, "registry_wiki_rows": n_reg}


def reference_report(rel: str) -> dict:
    """{reference name: {"dangling": n, "sample": [...], "seconds": s, ...}} for every reference of REFERENCES that this release has, the ids inside the
    cards' JSON, the vector ids, the tombstones that still have a registry row and the text index count. Read-only; a reference whose table or column is
    not in the release is left out. {} when there is no registry.sqlite."""
    reg = _registry_table(rel)
    if reg is None:
        return {}
    out: dict = {}
    by_file: dict = {}
    for f, t, c, tgt in REFERENCES:
        by_file.setdefault(f, []).append((t, c, tgt))
    for f, refs in by_file.items():
        db = _open_with_registry(rel, f)
        if db is None:
            continue
        try:
            for t, c, tgt in refs:
                t0 = time.time()
                r = _dangling_column(db, t, c, tgt, reg)
                if r is not None:
                    r["seconds"] = round(time.time() - t0, 1)
                    out[ref_name(f, t, c)] = r
        finally:
            db.close()
    t0 = time.time()
    seen = scan_cards(rel)
    if seen:
        dead = _dead_card_ids(rel, seen, reg)
        bad = scan_cards(rel, dead) if any(dead.values()) else {f: {} for f in CARD_FIELDS}
        sec = round(time.time() - t0, 1)
        for field, name in (("r", "lookup.cards.r"), ("p", "lookup.cards.p"), ("site", "lookup.cards.o.site"), ("dict", "lookup.cards.dict")):
            ids = sorted(dead[field])
            out[name] = {"dangling": len(bad[field]), "sample": ids[:REF_SAMPLE], "ids": len(ids), "cards": sorted(bad[field])[:REF_SAMPLE], "seconds": sec}
    # suggest_top.docs: the item ids of a prefix, as text
    lp = os.path.join(rel, "lookup.sqlite")
    if os.path.isfile(lp):
        t0 = time.time()
        db = _open_with_registry(rel, "lookup.sqlite")
        try:
            if _has_table(db, "suggest_top"):
                ids = set()
                for (docs,) in db.execute("SELECT docs FROM suggest_top"):
                    ids.update(int(x) for x in json.loads(docs))          # a JSON list, as ReleaseLookups.suggest_top2 reads it
                dead = sorted(_dead_ids(db, ids, f"SELECT doc_id FROM r.{reg}"))
                out["lookup.suggest_top.docs"] = {"dangling": len(dead), "sample": dead[:REF_SAMPLE], "seconds": round(time.time() - t0, 1)}
        finally:
            db.close()
    for k, v in _vector_ids(rel, reg).items():
        out[k] = v
    ts = _tombstones_in_registry(rel, reg)
    if ts is not None:
        out["registry.tombstones.in_registry"] = ts
    tx = _text_index_count(rel, reg)
    if tx is not None:
        out["text.wiki.docs_vs_registry"] = tx
    return out


def reference_problems(rel: str, report: dict | None = None) -> tuple[list[str], list[str]]:
    """data check 6: -> (problems, warnings). A problem is a reference with dangling values over its REF_CEILING (none, for most); a warning is one at or under
    its ceiling (the daily's result carries it every day) or a check that could not run here (a "skipped" entry: it is never silent)."""
    problems, warnings = [], []
    for name, r in sorted((reference_report(rel) if report is None else report).items()):
        if r.get("skipped"):
            warnings.append(f"refs: {name}: {r['skipped']}")
        elif r["dangling"]:
            extra = f" (index {r['index_docs']} docs, registry {r['registry_wiki_rows']} wiki rows)" if "index_docs" in r else ""
            line = f"refs: {name}: {r['dangling']} values name a row that does not exist (first {r['sample'][:3]}){extra}"
            if name in REF_CEILING and r["dangling"] <= REF_CEILING[name]:
                warnings.append(f"{line}; known, ceiling {REF_CEILING[name]} (the frozen index; a rebuild removes them)")
            else:
                problems.append(line)
    return problems, warnings


def run(rel: str, previous: str | None = None, unchanged: tuple | list = (), tranco_free: bool = True, allow_free_pages: bool = False) -> dict:
    """-> {"ok": bool, "problems": [...], "sqlguard": {...}, "regdiff": {...}, "check": [...], "seconds": n}. Raises nothing for a finding."""
    t0 = time.time()
    problems: list[str] = []
    import release_v1 as rv
    import release_check as rc
    import regdiff
    # allow_free_pages (the daily job): a day applies its row changes in place with secure_delete ON and no VACUUM (update_common.py:
    # a VACUUM of 13 GB of databases a day is not worth it), so a deleted row leaves a free page whose bytes were zeroed. The guard's
    # freelist rule exists to find deleted rows that remain readable; for the daily job that is proven by secure_delete, not by an empty list.
    files = sqlite_files(rel)
    if not files:
        problems.append(f"{rel}: no SQLite file to guard — not a release folder?")
    guard = {}
    for p in files:
        r = rv.sqlguard_file(p)
        found = [x for x in r["problems"] if not (allow_free_pages and x.startswith("freelist_count"))]
        guard[os.path.relpath(p, rel)] = found
        problems += [f"sqlguard {os.path.relpath(p, rel)}: {x}" for x in found]
    rd = None
    if previous:
        reg_new, reg_old = os.path.join(rel, "registry.sqlite"), os.path.join(previous, "registry.sqlite")
        for p in (reg_new, reg_old):
            if not os.path.isfile(p):
                problems.append(f"regdiff: {p} is missing")
        if not problems or all(os.path.isfile(p) for p in (reg_new, reg_old)):
            rd, rd_problems = regdiff.diff(reg_old, reg_new, list(unchanged))
            problems += [f"regdiff: {x}" for x in rd_problems]
    elif unchanged:
        problems.append("regdiff: --unchanged needs --previous")
    errs = rc.check_release(rel, None, tranco_free=tranco_free)
    problems += [f"check: {e}" for e in errs]
    problems += names_problems(rel)
    ref_problems, ref_warnings = reference_problems(rel)
    problems += ref_problems
    return {"stage": "data-checks", "release": rel, "previous": previous, "ok": not problems, "problems": problems, "sqlguard": guard,
            "regdiff": rd and {"types": rd["types"], "unchanged": rd["unchanged"], "ids_reused_from_old_tombstones": rd["ids_reused_from_old_tombstones"]},
            "check": errs, "ref_warnings": ref_warnings, "seconds": round(time.time() - t0, 1)}


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "refs":
        t0 = time.time()
        rep = reference_report(argv[1])
        for k, v in sorted(rep.items()):
            print(json.dumps({"ref": k, **v}, sort_keys=True))
        print(json.dumps({"stage": "refs", "release": argv[1], "references": len(rep), "dangling": {k: v["dangling"] for k, v in rep.items() if v["dangling"]},
                          "seconds": round(time.time() - t0, 1)}, sort_keys=True))
        return 0
    if len(argv) < 2 or argv[0] != "run":
        print(__doc__)
        return 2
    rel, previous, unchanged = argv[1], None, []
    a = argv[2:]
    if "--previous" in a:
        previous = a[a.index("--previous") + 1]
    if "--unchanged" in a:
        unchanged = [x for x in a[a.index("--unchanged") + 1].split(",") if x]
    res = run(rel, previous, unchanged)
    print(json.dumps(res, sort_keys=True))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
