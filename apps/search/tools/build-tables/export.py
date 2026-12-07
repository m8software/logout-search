#!/usr/bin/env python3
"""Write the build tables (release/build_tables.py) from a build database, once. The ONE place a release build's input meets a
database server; every release stage reads the files this writes.

    export.py OUT_DIR [--only stage,signals,web-input,anchor-phrases]

Connection: the usual PG* environment (PGHOST, PGDATABASE, PGUSER) and PG_DSN / PG_SEARCH_DSN for the statements the release
code names (release/export.py). The source guards run first: the database must be release-profiled (no readable page text,
ADR-059) and hold no browsing history. Every statement goes through the release's own SQL guards (build.guard_sql,
export.check_sql_one) before it runs; the statements are the release code's own constants, so they cannot drift from the
readers, and each table records the sha256 of its statement.

The pages are not exported here: they come from the pages store (SEARCH_PAGES_STORE, release/pages_store.py). When that
variable is set, s_pages and the open-dump half of s_answer are left to the store, as the stage reads them.

One export makes one set of tables. The importers on the build database still write Postgres, so anything new (a crawl, a
re-derived table) reaches a release only through another export of a newer copy, and the pinned tables of an older copy are old
data: a release built on them holds the Wikipedia articles, pages and sites of that copy, which the daily chain's wiki-unchanged
check (rebase_daily.py, regdiff) will refuse to continue from. This tool and tools/build-tables/export.sh go when the importers
write files (SEARCH-POSTGRES-EXIT.md), not when the first export is done.

Run it on a COPY of the pinned input tree (a reflink copy of <inputs root>/pg), never on the pinned folder itself: starting the
server writes into its data folder, and the pinned tree would no longer verify against its lock.
"""
from __future__ import annotations

import argparse
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SEARCH = os.path.join(HERE, "..", "..")
for sub in ("release", "importer", os.path.join("tools", "sqlite_lookups")):
    sys.path.insert(0, os.path.join(SEARCH, sub))

import build as lookup_build  # noqa: E402
import build_tables as bt  # noqa: E402
import export as ex  # noqa: E402
import pages_store  # noqa: E402
import release_v1 as rv  # noqa: E402


def log(msg: str) -> None:
    print(f"[export {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def export_stage(pg, out_dir: str, store: str | None) -> dict:
    """tables s_* of build.STAGE: the rows of each statement, with the conversions the stage always applied (JSON text, float32)."""
    have = {r[0] for r in pg.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")}
    for _t, (_c, sql) in lookup_build.STAGE.items():
        if sql:
            lookup_build.guard_sql(sql)
    w = bt.Writer(bt.path_of(out_dir, "stage"), "tables of tools/sqlite_lookups/build.py STAGE, one per statement")
    if store:
        have = have | {"page_docs"}                     # the store stands in for the table
    counts = {}
    for t, (cols, sql) in lookup_build.STAGE.items():
        w.db.execute(f"CREATE TABLE {t} ({cols})")
        n_rows = 0
        if sql is not None and lookup_build.OPTIONAL_SOURCE.get(t, "") in have | {""}:
            q = sql
            if store and t in lookup_build.STORE_SQL:   # the page_docs half comes from the store's files at stage time
                q = lookup_build.STORE_SQL[t]
            if q is not None:
                n = len(cols.split(","))
                ins = f"INSERT OR IGNORE INTO {t} VALUES ({','.join('?' * n)})"
                rc = lookup_build.REAL_COLS.get(t, ())
                with pg.cursor(name=f"s{t}") as cur:
                    cur.itersize = 20000
                    cur.execute(q)
                    while True:
                        b = cur.fetchmany(20000)
                        if not b:
                            break
                        if t in ("s_top", "s_phrases"):
                            b = [(r[0], lookup_build.js(r[1]), lookup_build.js(r[2])) for r in b]
                        if rc:
                            b = [tuple(lookup_build.f32(v) if i in rc else v for i, v in enumerate(r)) for r in b]
                        w.db.executemany(ins, b)
        if sql is not None:
            w.db.commit()
            n_rows = w.db.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            w.raw_table(t, cols, lookup_build.used_sql(t, store), n_rows)       # the statement that ran, not the declared one
            counts[t] = n_rows
            log(f"stage {t}: {n_rows}")
    w.close()
    return counts


def export_statements(kind: str, out_dir: str, statements: dict, dsn_of) -> dict:
    """One table per statement (c0..cN, in the statement's order)."""
    w = bt.Writer(bt.path_of(out_dir, kind), f"{kind}: the rows of the release statements, in their order")
    counts = {}
    for name, (sql, ncols) in statements.items():
        counts[name] = w.table(name, sql, rv.stream(dsn_of(name), sql), ncols)
        log(f"{kind} {name}: {counts[name]}")
    w.close()
    return counts


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("out")
    ap.add_argument("--only", default="stage,signals,web-input,anchor-phrases")
    a = ap.parse_args()
    want = set(a.only.split(","))
    os.makedirs(a.out, exist_ok=True)
    import psycopg
    store = pages_store.store_dir()
    t0 = time.time()
    src = ex.check_source()
    log(f"source guards: {src}")
    log(f"history on wiki_pop's database: {ex.check_history(ex.PG_SEARCH_DSN, ['wiki_pop'])}")
    for q in list(rv.WEB_INPUT_SQL.values()) + [rv.ANCHOR_PHRASE_SQL]:
        ex.check_sql_one(q)
    for name, (_db, q) in rv.SIGNAL_SQL.items():
        ex.check_sql_one(q, allow_tables=("wiki_pop",) if name == "wiki_pop" else ())
    if "stage" in want:
        with psycopg.connect() as pg:
            pg.execute("SET statement_timeout = 0")
            export_stage(pg, a.out, store)
    if "signals" in want:
        export_statements("signals", a.out, {k: (q, rv.SIGNAL_COLS[k]) for k, (_d, q) in rv.SIGNAL_SQL.items()},
                          lambda k: rv._dsn(rv.SIGNAL_SQL[k][0]))
    if "web-input" in want:
        cols = rv._web_input_mod().COLS
        export_statements("web-input", a.out, {k: (q, 1 + cols[k]) for k, q in rv.WEB_INPUT_SQL.items() if k != "pages"},
                          lambda k: ex.PG_DSN)
    if "anchor-phrases" in want:
        export_statements("anchor-phrases", a.out, {"anchor_phrase_src": (rv.ANCHOR_PHRASE_SQL, 3)}, lambda k: ex.PG_DSN)
    log(f"done in {round(time.time() - t0)} s; next: pin_inputs.py pin {a.out}; then {sys.argv[0]} is not needed again")
    return 0


if __name__ == "__main__":
    sys.exit(main())
