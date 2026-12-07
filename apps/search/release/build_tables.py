#!/usr/bin/env python3
"""The build tables as files: what four release stages read besides their own inputs.

A release stage that needs rows of the build database (the lookup stage's staging copy, signals, the web-index rows,
anchor phrases) reads them from one SQLite file per stage, written from the build database and pinned like every
other input (build/pin_inputs.py). The stages never open a database server.

    <DIR>/stage-raw.sqlite      tables s_*  (tools/sqlite_lookups/build.py STAGE: the rows of each statement)
    <DIR>/signals.sqlite        one table per release_v1.SIGNAL_SQL key
    <DIR>/web-input.sqlite      tables sites, anchors (release_v1.WEB_INPUT_SQL; the pages come from the pages store)
    <DIR>/anchor-phrases.sqlite table anchor_phrase_src (release_v1.ANCHOR_PHRASE_SQL)

Every table is the rows of ONE statement, in the order the statement gave them. The file records the sha256 of that
statement (whitespace folded) and its row count in `export_meta`: a reader whose current statement differs, whose file
is missing, or whose table has lost rows refuses and says to export again. Statements carry code-side filters (the
block list, the domains whose pages never ship), so a changed filter must not go on using rows made under the old one.

This module is the reader and writer of those files and nothing else: it has no database client. The tool that fills
the files from a build database is tools/build-tables/export.sh.

    build_tables.py check DIR       every file of DIR: format, row counts, statement hashes against the current code
    build_tables.py counts DIR      table, rows (for a release note)
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import sys

FORMAT = "build-tables/1"
FILES = {"stage": "stage-raw.sqlite", "signals": "signals.sqlite", "web-input": "web-input.sqlite",
         "anchor-phrases": "anchor-phrases.sqlite"}


def sql_sha256(sql: str) -> str:
    """sha256 of a statement with its whitespace folded (re-wrapping a statement must not invalidate the files)."""
    return hashlib.sha256(" ".join(sql.split()).encode("utf-8")).hexdigest()


def path_of(tables_dir: str, kind: str) -> str:
    return os.path.join(tables_dir, FILES[kind])


def _open_ro(path: str) -> sqlite3.Connection:
    if not os.path.isfile(path):
        sys.exit(f"build tables: {path} is missing. It is written from a copy of the build database by tools/build-tables/export.sh "
                 "and pinned with build/pin_inputs.py; a release build never creates it — refusing")
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        fmt = db.execute("SELECT sql_sha256 FROM export_meta WHERE name = '_format'").fetchone()
    except sqlite3.DatabaseError as e:
        sys.exit(f"build tables: {path} is not a build-tables file ({e}) — refusing")
    if not fmt or fmt[0] != FORMAT:
        sys.exit(f"build tables: {path} has format {fmt[0] if fmt else None!r}, this code reads {FORMAT!r} — refusing")
    return db


def _meta(db: sqlite3.Connection, path: str, table: str, sql: str | None) -> int:
    """The recorded row count of TABLE, after checking the statement it was made by is the one the code has now."""
    m = db.execute("SELECT sql_sha256, rows FROM export_meta WHERE name = ?", (table,)).fetchone()
    if not m:
        sys.exit(f"build tables: {path} has no table {table!r} — export again with the current code (tools/build-tables/export.sh) — refusing")
    if sql is not None and m[0] != sql_sha256(sql):
        sys.exit(f"build tables: {path}: the statement of {table!r} changed since the rows were exported "
                 f"(file {m[0][:12]}, code {sql_sha256(sql)[:12]}); its filters are part of the data — export again — refusing")
    return m[1]


def read_rows(tables_dir: str, kind: str, table: str, sql: str, ncols: int):
    """The rows (tuples of NCOLS values) of one exported statement, in the statement's own order."""
    path = path_of(tables_dir, kind)
    db = _open_ro(path)
    want = _meta(db, path, table, sql)
    width = len(db.execute(f'PRAGMA table_info("{table}")').fetchall()) - 1
    if width != ncols:
        sys.exit(f"build tables: {path}: {table!r} has {width} columns, the stage reads {ncols} — refusing")
    cols = ", ".join(f"c{i}" for i in range(ncols))
    got = 0
    for row in db.execute(f'SELECT {cols} FROM "{table}" ORDER BY id'):
        got += 1
        yield row
    if got != want:
        sys.exit(f"build tables: {path}: {table!r} holds {got} rows, the export recorded {want} (a truncated copy?) — refusing")
    db.close()


def require(tables_dir: str, kind: str, statements: dict) -> None:
    """Before a stage writes anything: the file is there, is ours, and holds every table made by the statement the code has now."""
    path = path_of(tables_dir, kind)
    db = _open_ro(path)
    for table, sql in statements.items():
        _meta(db, path, table, sql)
    db.close()


def read_raw_stage(tables_dir: str, table: str, sql: str | None, cols: str) -> tuple[sqlite3.Connection, int]:
    """The staging file's table (its own column list, rows in insertion order); returns the open file and its row count."""
    path = path_of(tables_dir, "stage")
    db = _open_ro(path)
    return db, _meta(db, path, table, sql)


class Writer:
    """Writes one build-tables file. Used by the exporter only; the tables of a file are written once, in order."""

    def __init__(self, path: str, note: str):
        if os.path.exists(path):
            os.remove(path)
        self.path = path
        self.db = sqlite3.connect(path)
        self.db.executescript("PRAGMA journal_mode = OFF; PRAGMA synchronous = OFF; PRAGMA temp_store = FILE; PRAGMA cache_size = -200000;"
                              "CREATE TABLE export_meta (name TEXT PRIMARY KEY, sql_sha256 TEXT, rows INTEGER);")
        self.db.execute("INSERT INTO export_meta VALUES ('_format', ?, 0)", (FORMAT,))
        self.db.execute("INSERT INTO export_meta VALUES ('_note', ?, 0)", (note,))

    def table(self, name: str, sql: str, rows, ncols: int) -> int:
        """A table c0..c(N-1) with an `id` that keeps the statement's order."""
        self.db.execute(f'CREATE TABLE "{name}" (id INTEGER PRIMARY KEY, ' + ", ".join(f"c{i}" for i in range(ncols)) + ")")
        ins = f'INSERT INTO "{name}" VALUES (NULL, ' + ",".join("?" * ncols) + ")"
        n = 0
        batch = []
        for r in rows:
            if len(r) != ncols:
                sys.exit(f"build tables: {name}: a row has {len(r)} columns, {ncols} expected — refusing")
            batch.append(tuple(r))
            if len(batch) >= 50000:
                self.db.executemany(ins, batch)
                n += len(batch)
                batch = []
        if batch:
            self.db.executemany(ins, batch)
            n += len(batch)
        self.db.execute("INSERT INTO export_meta VALUES (?, ?, ?)", (name, sql_sha256(sql), n))
        self.db.commit()
        return n

    def raw_table(self, name: str, cols_ddl: str, sql: str | None, n: int) -> None:
        """A staging table made by the caller with its own columns: only its record is written here."""
        self.db.execute("INSERT INTO export_meta VALUES (?, ?, ?)", (name, sql_sha256(sql) if sql else "", n))   # "" = no statement ran

    def close(self) -> None:
        self.db.commit()
        self.db.execute("VACUUM")
        self.db.close()


def check(tables_dir: str, statements: dict) -> list[str]:
    """Every file of the folder against the statements the code has now: {kind: {table: sql}}. Returns the faults."""
    faults = []
    for kind, tables in statements.items():
        path = path_of(tables_dir, kind)
        if not os.path.isfile(path):
            faults.append(f"{FILES[kind]}: missing")
            continue
        db = _open_ro(path)
        for table, sql in tables.items():
            m = db.execute("SELECT sql_sha256, rows FROM export_meta WHERE name = ?", (table,)).fetchone()
            if not m:
                faults.append(f"{FILES[kind]}: no table {table}")
                continue
            if sql and m[0] != sql_sha256(sql):
                faults.append(f"{FILES[kind]}: {table}: statement changed since the export")
            have = db.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
            if have != m[1]:
                faults.append(f"{FILES[kind]}: {table}: {have} rows, recorded {m[1]}")
        db.close()
    return faults


def _statements() -> dict:
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, here)
    sys.path.insert(0, os.path.join(here, "..", "tools", "sqlite_lookups"))
    import release_v1 as rv
    import build as lookup_build
    import pages_store
    store = pages_store.store_dir()          # the statement that runs depends on whether the pages come from the store
    return {"stage": {t: lookup_build.used_sql(t, store) for t in lookup_build.STAGE if lookup_build.used_sql(t, store)},
            "signals": {k: q for k, (_d, q) in rv.SIGNAL_SQL.items()},
            "web-input": {k: q for k, q in rv.WEB_INPUT_SQL.items() if k != "pages"},
            "anchor-phrases": {"anchor_phrase_src": rv.ANCHOR_PHRASE_SQL}}


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] not in ("check", "counts"):
        print(__doc__)
        return 2
    cmd, d = argv
    if cmd == "counts":
        for kind in FILES:
            p = path_of(d, kind)
            if os.path.isfile(p):
                db = _open_ro(p)
                for name, n in db.execute("SELECT name, rows FROM export_meta WHERE name NOT LIKE '\\_%' ESCAPE '\\' ORDER BY name"):
                    print(f"{FILES[kind]}\t{name}\t{n}")
        return 0
    faults = check(d, _statements())
    for f in faults:
        print("FAULT", f)
    print(f"build tables {d}: {'ok' if not faults else str(len(faults)) + ' fault(s)'}")
    return 1 if faults else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
