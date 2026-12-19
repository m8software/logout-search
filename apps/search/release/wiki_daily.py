#!/usr/bin/env python3
"""Unattended daily Wikipedia refresh orchestrator (catch-up / incr -> embed -> text/ivf/sqlite release -> phase 4 -> update pkg).

    wiki_daily.py run --day YYYYMMDD --state STATE.sqlite --prev-release DIR --out-release DIR
                      --out-pkg DIR --work DIR [options] [--dry-run]

Reads daily Wikimedia incremental dump + delete log (with 8-hour vandalism hold), runs wikidelta.py incr, prepares embed
texts for a pluggable --embed-cmd (stubbed in offline tests; GPU pod / runner in production), updates SQLite release tables
and text/vector deltas, runs Phase 4 release_delta.py against stored answers, builds and self-tests a row-level update
package via update_pkg.py, and writes/updates signed package.json + latest.json manifest entries.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import types
import unicodedata
import urllib.request
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
SEARCH_DIR = os.path.dirname(HERE)
IMPORTER_DIR = os.path.join(SEARCH_DIR, "importer")
TWIN_DIR = os.path.join(SEARCH_DIR, "twin")
LOOKUP_TOOLS_DIR = os.path.join(SEARCH_DIR, "tools", "sqlite_lookups")

for _d in (HERE, IMPORTER_DIR, LOOKUP_TOOLS_DIR):
    if _d not in sys.path:
        sys.path.insert(0, _d)

try:
    import psycopg  # noqa: F401 - release modules import it at top level without connecting here
except ImportError:
    _pg = types.ModuleType("psycopg")
    _pg.Error = Exception
    sys.modules["psycopg"] = _pg

import data_checks as dc  # noqa: E402  (the checks a full release passes too:)
import hf_dataset as hd  # noqa: E402
import trgm  # noqa: E402
import update_common as uc  # noqa: E402
import wiki_noop  # noqa: E402
import wikidelta as wd  # noqa: E402
from daily_stages import Stages, StageInjected, ident_dir, ident_file, sign_spec, write_atomic  # noqa: E402,F401

INCR_URL_TEMPLATE = "https://dumps.wikimedia.org/other/incr/enwiki/{day}/enwiki-{day}-pages-meta-hist-incr.xml.bz2"
UA = wd.UA
N_TITLE = 1
CARD_LEAD_CHARS = 1000
N_ALIAS = 2


def log(msg: str) -> None:
    print(f"[wiki-daily {time.strftime('%H:%M:%S')}] {msg}", flush=True)


_sign_spec = sign_spec      # the one definition is daily_stages.sign_spec (release/rehearse.py checks the same function)


def _run(cmd: list[str], env: dict | None = None) -> str:
    merged = dict(os.environ)
    if env:
        merged.update(env)
    r = subprocess.run(cmd, env=merged, capture_output=True, text=True)
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip()[-1200:]
        raise RuntimeError(f"command failed ({r.returncode}): {' '.join(cmd)}\n{tail}")
    return r.stdout


def fetch_incremental(pages: str | None, day: str, url_template: str, work_incr_dir: str, sha1sums: str | None = None,
                      dry_run: bool = False) -> dict:
    """Resolve local/cmd dump path or download from Wikimedia (resumable/atomic .part file, optional sha1 check)."""
    os.makedirs(work_incr_dir, exist_ok=True)
    target = pages or url_template.format(day=day)
    if target.startswith("cmd:"):
        return {"source": target, "path": target, "fetched": False}
    if target.startswith("file://"):
        local = target[7:]
        if not os.path.isfile(local):
            raise RuntimeError(f"incremental dump missing: {local}")
        return {"source": target, "path": local, "bytes": os.path.getsize(local), "fetched": False}
    if not target.startswith(("http://", "https://")):
        if not os.path.isfile(target):
            raise RuntimeError(f"incremental dump missing: {target}")
        return {"source": target, "path": os.path.abspath(target), "bytes": os.path.getsize(target), "fetched": False}

    fname = os.path.basename(target.split("?", 1)[0]) or f"enwiki-{day}-pages-meta-hist-incr.xml.bz2"
    dst = os.path.join(work_incr_dir, fname)
    if dry_run and not os.path.exists(dst):
        req = urllib.request.Request(target, method="HEAD", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return {"source": target, "path": dst, "status": resp.status, "fetched": False, "would_download": True}
    if not os.path.isfile(dst):
        part = dst + ".part"
        req = urllib.request.Request(target, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=120) as resp, open(part, "wb") as out:
            while chunk := resp.read(1 << 20):
                out.write(chunk)
        os.replace(part, dst)
    if sha1sums:
        want = _read_sha1_entry(sha1sums, fname)
        if want:
            h = hashlib.sha1()
            with open(dst, "rb") as f:
                while chunk := f.read(1 << 20):
                    h.update(chunk)
            if h.hexdigest() != want:
                raise RuntimeError(f"{dst}: sha1 {h.hexdigest()} != expected {want}")
    return {"source": target, "path": dst, "bytes": os.path.getsize(dst), "fetched": True}


def _read_sha1_entry(src: str, filename: str) -> str | None:
    if src.startswith(("http://", "https://")):
        req = urllib.request.Request(src, headers={"User-Agent": UA})
        txt = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")
    else:
        txt = open(src, encoding="utf-8", errors="replace").read()
    for line in txt.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and os.path.basename(parts[1]) == filename:
            return parts[0].lower()
    return None


def _count_gz_lines(path: str) -> int:
    if not os.path.exists(path):
        return 0
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return sum(1 for _ in f)


def _read_delta_files(changed_gz: str, deleted_tsv: str):
    changed = []
    with gzip.open(changed_gz, "rt", encoding="utf-8", newline="") as f:
        for line in f:
            p = line.rstrip("\n").split("\t")
            changed.append((
                p[0], int(p[1]), int(p[2]),
                wd.unescape(p[3]) or "",
                "",                                      # headings and infobox are used by the text delta, which reads the file itself
                (wd.unescape(p[5]) or "")[:CARD_LEAD_CHARS],     # cards hold the first 1000 characters: a 2 M-row catch-up stays small
                "",
                wd.unescape(p[7]) or "",
            ))
    deleted = []
    with open(deleted_tsv, encoding="utf-8", newline="") as f:
        for line in f:
            if line.strip():
                p = line.rstrip("\n").split("\t")
                deleted.append((int(p[0]), wd.unescape(p[1]) or p[1] if len(p) > 1 else ""))
    return changed, deleted


def _copy_release_skeleton(prev_rel: str, stage_rel: str, prev_manifest: dict, rec=None) -> None:
    """Copy PREV_REL into stage_rel: a writable clone (cp --reflink=auto) of the SQLite files that will be patched, which shares the old file's blocks
    until a page is written and never changes the old file; hard links for unchanged files."""
    skip_dirs = ("text/wiki", "vectors/ivf")
    mutable_files = {"registry.sqlite", "lookup.sqlite", "pictures.sqlite"}
    skip_exact = {"manifest.json", "manifest.json.sig"}
    os.makedirs(stage_rel, exist_ok=True)
    for entry in prev_manifest.get("files", []):
        rel = entry["path"]
        if rel in skip_exact or any(rel == d or rel.startswith(d + "/") for d in skip_dirs):
            continue
        src = os.path.join(prev_rel, rel)
        dst = os.path.join(stage_rel, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if rel in mutable_files:
            uc.copy_file(src, dst)             # a clone where the filesystem has reflinks (btrfs, xfs, zfs 2.2), a copy where not ( 2.5)
            if rec is not None:
                rec.baseline(rel)
        else:
            try:
                os.link(src, dst)
            except OSError:
                shutil.copyfile(src, dst)


# Files a release carries from its predecessor that name their release. The engine refuses the pages' IVF folder when its
# `release` is not the engine's (sem_ivf.IvfIndex: "built for release rc15, engine expects rc16": rc16's first scratch engine
# stayed at 503 for that reason, 2026-11-17). The Tantivy sidecars are stamped likewise. SQLite files that stay at the
# predecessor's values keep their old built_release on purpose (derived data not refreshed this round).
SIDECARS = (("vectors/pages-ivf/ivf.json", "release", 1), ("text/sites/sites/release.json", "built_release", None),
            ("text/sites/pages/release.json", "built_release", None), ("text/sites/anchors/release.json", "built_release", None),
            ("text/typo/release.json", "built_release", None))


def stamp_carried_sidecars(rel_dir: str, release_id: str) -> list[str]:
    """Stamp the carried-over sidecars with this release's id. Writes a NEW file and replaces the old, so a hard link to the
    predecessor's file is broken and the predecessor is never touched."""
    done = []
    for rel, key, indent in SIDECARS:
        p = os.path.join(rel_dir, rel)
        if not os.path.isfile(p):
            continue
        j = json.load(open(p, encoding="utf-8"))
        if j.get(key) == release_id:
            continue
        j[key] = release_id
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            f.write(json.dumps(j, indent=indent, sort_keys=True) + "\n")
        os.replace(p + ".tmp", p)
        done.append(rel)
    return done


def _table_names(db: sqlite3.Connection) -> set[str]:
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _rel(rec, path: str) -> str:
    """The path of a release file relative to the release folder the change set watches."""
    return os.path.relpath(path, rec.new_dir).replace(os.sep, "/")


def _set_meta(db: sqlite3.Connection, key: str, value: str, rec=None, rel: str = None) -> None:
    if "meta" in _table_names(db):
        db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))
        if rec is not None:
            rec.touch(rel, "meta", [(key,)])


_RETURNING = sqlite3.sqlite_version_info >= (3, 35)


def _delete_keys(db: sqlite3.Connection, table: str, where: str, params=(), rec=None, rel: str = None) -> int:
    """DELETE FROM table WHERE where, telling the change set the primary key of every row it removed (RETURNING; a SQLite older than 3.35
    selects them first). A table without a declared key cannot be recorded: the file is then left to the package builder's own diff."""
    if rec is None:
        return db.execute(f"DELETE FROM {uc._q(table)} WHERE {where}", params).rowcount
    pk = uc._cols(db, table)[1]
    if not pk:
        rec.uncovered(rel, f"table {table} has no declared primary key")
        return db.execute(f"DELETE FROM {uc._q(table)} WHERE {where}", params).rowcount
    sel = ", ".join(uc._q(c) for c in pk)
    if _RETURNING:
        rows = db.execute(f"DELETE FROM {uc._q(table)} WHERE {where} RETURNING {sel}", params).fetchall()
    else:
        rows = db.execute(f"SELECT {sel} FROM {uc._q(table)} WHERE {where}", params).fetchall()
        db.execute(f"DELETE FROM {uc._q(table)} WHERE {where}", params)
    rec.touch(rel, table, rows)
    return len(rows)


def _update_registry(reg_path: str, changed: list, deleted: list, release_id: str, rec=None, noop: bool = False) -> dict:
    rel = _rel(rec, reg_path) if rec is not None else None
    if rec is not None:
        rec.begin(rel)
    db = sqlite3.connect(reg_path)
    meta = dict(db.execute("SELECT key, value FROM meta")) if "meta" in _table_names(db) else {}
    shift = int(meta.get("type_shift", 28))
    lo, hi = 1 << shift, 2 << shift
    by_pid = {ext: doc_id for doc_id, ext in db.execute(
        "SELECT doc_id, ext FROM registry WHERE doc_id >= ? AND doc_id < ?", (lo, hi))}
    hi_live = db.execute("SELECT max(doc_id) FROM registry WHERE doc_id >= ? AND doc_id < ?", (lo, hi)).fetchone()[0]
    hi_tomb = db.execute("SELECT max(doc_id) FROM tombstones WHERE doc_id >= ? AND doc_id < ?", (lo, hi)).fetchone()[0]
    next_id = max([x for x in (hi_live, hi_tomb) if x is not None], default=lo - 1) + 1

    upserted_ids: dict[int, tuple[int, str, str, str]] = {}
    stats = {"updated": 0, "inserted": 0, "tombstoned": 0}
    if noop:
        stats["same_title"] = 0
    for op, pid, _rid, title, _hd, lead, _ib, aliases in changed:
        if op == wiki_noop.OP:
            continue                                  # the no-op filter proved every row of this page already as it will be written (wiki_noop.py)
        if pid in by_pid:
            did = by_pid[pid]
            if noop and db.execute("SELECT title FROM registry WHERE doc_id = ?", (did,)).fetchone() == (title,):
                stats["same_title"] += 1              # the row would be written back as it is: not written, not in the change set
            else:
                db.execute("UPDATE registry SET title = ? WHERE doc_id = ?", (title, did))
                stats["updated"] += 1
                if rec is not None:
                    rec.touch(rel, "registry", [(did,)])
        else:
            did = next_id
            next_id += 1
            by_pid[pid] = did
            db.execute("INSERT INTO registry (doc_id, ext, host_id, path, title, alt) VALUES (?, ?, NULL, NULL, ?, NULL)",
                       (did, pid, title))
            stats["inserted"] += 1
            if rec is not None:
                rec.touch(rel, "registry", [(did,)])
        upserted_ids[pid] = (did, title, lead, aliases)

    deleted_dids: list[int] = []
    for pid, _title in deleted:
        did = by_pid.pop(pid, None)
        if did is None:
            continue
        db.execute("DELETE FROM registry WHERE doc_id = ?", (did,))
        db.execute("INSERT OR IGNORE INTO tombstones (doc_id, removed_release) VALUES (?, ?)", (did, release_id))
        if rec is not None:
            rec.touch(rel, "registry", [(did,)])
            rec.touch(rel, "tombstones", [(did,)])
        deleted_dids.append(did)
        stats["tombstoned"] += 1

    _set_meta(db, "built_release", release_id, rec, rel)
    db.commit()
    db.close()
    if rec is not None:
        rec.seal(rel)
    return {"stats": stats, "upserted": upserted_ids, "deleted_dids": deleted_dids, "shift": shift}


_NOT_ALNUM_MARKS = ((0x300, 0x36F), (0x1AB0, 0x1AFF), (0x1DC0, 0x1DFF), (0x20D0, 0x20FF), (0xFE00, 0xFE0F), (0xFE20, 0xFE2F))


def _is_alnum(ch: str) -> bool:
    """glibc iswalnum, the test the base build's key used: letters and decimal digits of every script, and the combining marks of the
    Indic, Thai... scripts, but not the Latin/Greek/Cyrillic accent marks, superscripts, fractions, symbols, or variation selectors.
    Measured against the rc15 lookup: 1,893,658 sampled titles, 44 differ (all the same emoji sequence)."""
    if ch < "\x80":
        return ch.isalnum()
    c = unicodedata.category(ch)
    if c[0] == "M":
        o = ord(ch)
        return not any(lo <= o <= hi for lo, hi in _NOT_ALNUM_MARKS)
    return c[0] == "L" or c in ("Nd", "Nl")


def name_key(s: str) -> str:
    """The base build's name key (wiki_aliases.norm): lower-case letters and digits only, everything else dropped."""
    return "".join(ch for ch in trgm.pg_lower(s) if _is_alnum(ch))


def article_names(title: str, aliases: str) -> list[tuple[str, int]]:
    """The names rows (name, kind) the base build (tools/sqlite_lookups/build.py, `nm`) gives one article: kind 1 = the title as written
    (wdoc.title, "Cam Skattebo": the exact-title tiers ask for it as written), kind 2 = the key of the title and of each alias, letters
    and digits only ("camskattebo": wiki_aliases.norm, which facts.py and the exact-name tier ask for). Both kinds are DISTINCT sets."""
    rows: dict[tuple[str, int], None] = {}
    if title:
        rows[(title, N_TITLE)] = None
    for t in [title] + aliases.split(" | "):
        k = name_key(t) if t else ""
        if k:                          # a title of symbols only has no key: the base build holds no empty name
            rows[(k, N_ALIAS)] = None
    return list(rows)


def repair_names(lookup_path: str, registry_path: str) -> dict:
    """One-time repair: give every wiki article of a release exactly the names rows the base build gives it.
    kind 1 = the registry title as written; kind 2 = name_key of the title plus name_key of every kind-2 name the article has now (the
    damaged daily update left its aliases as lower-cased text with spaces: their keys are what the base holds; a base-correct key maps to
    itself); empty keys skipped; no duplicates. Only kinds 1 and 2 of articles the registry holds are touched; the other kinds, other
    document types and the other tables are not. Idempotent: a second run changes nothing. One transaction, in place."""
    t0 = time.time()
    db = sqlite3.connect(f"file:{lookup_path}?mode=rw", uri=True)
    db.create_function("nk", 1, name_key, deterministic=True)
    db.execute("ATTACH ? AS r", (f"file:{registry_path}?mode=ro",))
    meta = dict(db.execute("SELECT key, value FROM r.meta"))
    shift = int(meta.get("type_shift", 28))
    lo, hi = 1 << shift, 2 << shift
    db.execute("CREATE TEMP TABLE docs (doc_id INTEGER PRIMARY KEY, title TEXT)")
    db.execute("INSERT INTO docs SELECT doc_id, title FROM r.registry WHERE doc_id >= ? AND doc_id < ? AND title IS NOT NULL AND title <> ''", (lo, hi))
    db.execute("CREATE TEMP TABLE want (name TEXT, kind INTEGER, doc_id INTEGER, PRIMARY KEY (name, kind, doc_id)) WITHOUT ROWID")
    db.execute("INSERT OR IGNORE INTO want SELECT title, ?, doc_id FROM docs", (N_TITLE,))
    db.execute("INSERT OR IGNORE INTO want SELECT nk(title), ?, doc_id FROM docs WHERE nk(title) <> ''", (N_ALIAS,))
    db.execute("INSERT OR IGNORE INTO want SELECT nk(name), ?, doc_id FROM names WHERE kind = ? AND doc_id >= ? AND doc_id < ? "
               "AND doc_id IN (SELECT doc_id FROM docs) AND nk(name) <> ''", (N_ALIAS, N_ALIAS, lo, hi))
    n_docs = db.execute("SELECT count(*) FROM docs").fetchone()[0]
    n_want = db.execute("SELECT count(*) FROM want").fetchone()[0]
    log(f"repair names: {n_docs:,} articles, {n_want:,} rows wanted ({round(time.time() - t0)} s)")
    removed = db.execute("DELETE FROM names WHERE kind IN (?, ?) AND doc_id >= ? AND doc_id < ? AND doc_id IN (SELECT doc_id FROM docs) AND "
                         "(flags <> 0 OR NOT EXISTS (SELECT 1 FROM want w WHERE w.name = names.name AND w.kind = names.kind AND w.doc_id = names.doc_id))",
                         (N_TITLE, N_ALIAS, lo, hi)).rowcount
    added = db.execute("INSERT OR IGNORE INTO names SELECT name, kind, doc_id, 0 FROM want").rowcount
    db.commit()
    db.execute("DETACH r")
    db.close()
    res = {"articles": n_docs, "names_wanted": n_want, "removed": removed, "added": added, "seconds": round(time.time() - t0)}
    log(f"repair names: {json.dumps(res, sort_keys=True)}")
    return res


class NamesIndex:
    """A side index of the wiki articles' rows of lookup.sqlite `names` BY doc_id, kept beside the daily's state and never shipped ( 2.7).
    `names` is keyed (name, kind, doc_id, flags): finding an article's rows means reading the whole table (the DELETE ... WHERE doc_id IN scan). The
    rows an article HAS are not derivable from the registry (its base aliases came from the dump, not from the daily), so this remembers them:
    one scan of the previous release's names the first day, then each day's inserts and deletes are applied to it.
    It describes ONE lookup.sqlite, named by its size and mtime_ns (the stamp). Used only when the stamp equals the previous release's file; any
    other state (first day, a failed day, repair_names touched the file, a restored backup) is rebuilt by the scan, so a wrong index is never read."""

    def __init__(self, path: str, prev_lookup: str, lo: int, hi: int):
        self.path, self.prev, self.lo, self.hi = path, prev_lookup, lo, hi
        st = os.stat(prev_lookup)
        self.want = f"{st.st_size}:{st.st_mtime_ns}"
        self.tmp = f"{path}.new{os.getpid()}"
        self.how = "index"
        ok = False
        if os.path.exists(path):
            try:
                c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
                ok = (c.execute("SELECT value FROM meta WHERE key = 'stamp'").fetchone() or [None])[0] == self.want
                c.close()
            except sqlite3.Error:
                ok = False
        if ok:
            shutil.copyfile(path, self.tmp)
            self.db = sqlite3.connect(self.tmp)
        else:
            self.how = "scan"
            if os.path.exists(self.tmp):
                os.remove(self.tmp)
            self.db = sqlite3.connect(self.tmp)
            self.db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID")
            self.db.execute("CREATE TABLE n (doc_id INTEGER, kind INTEGER, name TEXT, flags INTEGER, PRIMARY KEY (doc_id, kind, name, flags)) WITHOUT ROWID")
            self.db.execute("ATTACH ? AS o", (prev_lookup,))             # the previous release is read-only: opened read-only
            self.db.execute("INSERT OR IGNORE INTO n SELECT doc_id, kind, name, flags FROM o.names WHERE doc_id >= ? AND doc_id < ?", (lo, hi))
            self.db.commit()
            self.db.execute("DETACH o")

    def rows(self, dids, kinds=None) -> list:
        """The (name, kind, doc_id, flags) rows the previous release has for these articles (only `kinds` when given)."""
        out = []
        for did in dids:
            for kind, name, flags in self.db.execute("SELECT kind, name, flags FROM n WHERE doc_id = ?", (did,)):
                if kinds is None or kind in kinds:
                    out.append((name, kind, did, flags))
        return out

    def apply(self, removed: list, added: list) -> None:
        self.db.executemany("DELETE FROM n WHERE doc_id = ? AND kind = ? AND name = ? AND flags = ?", [(d, k, n, f) for n, k, d, f in removed])
        self.db.executemany("INSERT OR IGNORE INTO n VALUES (?, ?, ?, ?)", [(d, k, n, f) for n, k, d, f in added])

    def save(self, new_lookup: str) -> None:
        """Stamp the index with the file it now describes and put it in place. Called once the lookup file is closed and sealed."""
        st = os.stat(new_lookup)
        self.db.execute("INSERT OR REPLACE INTO meta VALUES ('stamp', ?)", (f"{st.st_size}:{st.st_mtime_ns}",))
        self.db.commit()
        self.db.close()
        os.replace(self.tmp, self.path)


def _update_lookup(lookup_path: str, reg_info: dict, release_id: str, rec=None, names_index: str = None, prev_lookup: str = None, noop: bool = False) -> dict:
    """names_index: a NamesIndex file (with prev_lookup, the previous release's lookup.sqlite): the names rows of the changed and deleted articles are
    deleted by key instead of by a scan of the whole table. Off by default."""
    if not os.path.exists(lookup_path):
        return {"skipped": "missing lookup.sqlite"}
    rel = _rel(rec, lookup_path) if rec is not None else None
    if rec is not None:
        rec.begin(rel)
    db = sqlite3.connect(lookup_path)
    tables = _table_names(db)
    _set_meta(db, "built_release", release_id, rec, rel)
    upserted = reg_info["upserted"]
    deleted_dids = reg_info["deleted_dids"]
    counts = {"cards_upserted": 0, "cards_deleted": 0, "names_updated": 0, "aliases_updated": 0, "trgm_updated": 0}

    if "cards" in tables:
        for _pid, (did, title, lead, _aliases) in upserted.items():
            cur = db.execute("SELECT c FROM cards WHERE doc_id = ?", (did,)).fetchone()
            obj = json.loads(zlib.decompress(cur[0])) if cur else {"t": 0}
            obj["l"] = lead[:CARD_LEAD_CHARS]        # rc15 cards hold the first 1000 characters of the lead (build.py LEAD_CHARS)
            if not isinstance(obj.get("t"), int):
                obj["t"] = title
            blob = zlib.compress(json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode(), 6)
            if noop and cur is not None and bytes(cur[0]) == blob:
                counts["cards_same"] = counts.get("cards_same", 0) + 1      # the row would be written back byte for byte: not written, not in the change set
                continue
            db.execute("INSERT OR REPLACE INTO cards VALUES (?, ?)", (did, blob))
            if rec is not None:
                rec.touch(rel, "cards", [(did,)])
            counts["cards_upserted"] += 1
            if counts["cards_upserted"] % 100_000 == 0:
                db.commit()                         # bounded rollback journal
        for did in deleted_dids:
            counts["cards_deleted"] += _delete_keys(db, "cards", "doc_id = ?", (did,), rec, rel)

    # names (PRIMARY KEY (name, kind, doc_id, flags)) and suggest_keys (PRIMARY KEY (key, doc_id, pos)) cannot be searched by doc_id:
    # a per-article DELETE scans the whole table, which on a 2 M-row catch-up ran for hours without finishing (2026-11-16).
    # One DELETE over the whole table with the ids in a temp table instead, then a bulk insert.
    db.execute("CREATE TEMP TABLE upd (doc_id INTEGER PRIMARY KEY)")
    db.execute("CREATE TEMP TABLE gone (doc_id INTEGER PRIMARY KEY)")
    db.executemany("INSERT OR IGNORE INTO upd VALUES (?)", ((did,) for (did, _t, _l, _a) in upserted.values()))
    db.executemany("INSERT OR IGNORE INTO gone VALUES (?)", ((did,) for did in deleted_dids))
    log(f"lookup: cards done ({counts['cards_upserted']:,} upserted, {counts['cards_deleted']:,} deleted)")
    nidx = None
    inserted_names: list = []
    if "names" in tables:
        if names_index and prev_lookup:
            nidx = NamesIndex(names_index, prev_lookup, 1 << int(reg_info.get("shift", 28)), 2 << int(reg_info.get("shift", 28)))
            counts["names_delete"] = nidx.how
            old_rows = nidx.rows([u[0] for u in upserted.values()], (N_TITLE, N_ALIAS)) + nidx.rows(deleted_dids)
            db.executemany("DELETE FROM names WHERE name = ? AND kind = ? AND doc_id = ? AND flags = ?", old_rows)
            if rec is not None:
                rec.touch(rel, "names", old_rows)
            nidx.removed = old_rows
        else:
            _delete_keys(db, "names", "doc_id IN (SELECT doc_id FROM upd) AND kind IN (?, ?)", (N_TITLE, N_ALIAS), rec, rel)
            _delete_keys(db, "names", "doc_id IN (SELECT doc_id FROM gone)", (), rec, rel)
        batch = []
        for _pid, (did, title, _lead, aliases) in upserted.items():
            batch.extend((n, k, did) for n, k in article_names(title, aliases))
            counts["names_updated"] += 1
            if len(batch) >= 200_000:
                db.executemany("INSERT OR IGNORE INTO names VALUES (?, ?, ?, 0)", batch)
                if rec is not None:
                    rec.touch(rel, "names", [(n, k, d, 0) for n, k, d in batch])
                inserted_names += [(n, k, d, 0) for n, k, d in batch] if nidx else []
                batch.clear()
        db.executemany("INSERT OR IGNORE INTO names VALUES (?, ?, ?, 0)", batch)
        if rec is not None:
            rec.touch(rel, "names", [(n, k, d, 0) for n, k, d in batch])
        inserted_names += [(n, k, d, 0) for n, k, d in batch] if nidx else []
        db.commit()

    log("lookup: names done")
    if "aliases" in tables:
        if rec is not None and uc._cols(db, "aliases")[1] != ["alias", "doc_id"]:
            rec.uncovered(rel, "table aliases has a key this recorder does not know")
        _delete_keys(db, "aliases", "doc_id IN (SELECT doc_id FROM upd) OR doc_id IN (SELECT doc_id FROM gone)", (), rec, rel)
        al_rows = [(trgm.pg_lower(al), did) for (did, _t, _l, aliases) in upserted.values()
                   for al in (a.strip() for a in aliases.split(" | ") if a.strip())]
        db.executemany("INSERT OR REPLACE INTO aliases (alias, doc_id) VALUES (?, ?)", al_rows)
        if rec is not None:
            rec.touch(rel, "aliases", al_rows)
        counts["aliases_updated"] = len(upserted)
        db.commit()

    if "suggest_items" in tables:
        _delete_keys(db, "suggest_items", "doc_id IN (SELECT doc_id FROM gone)", (), rec, rel)
    if "suggest_keys" in tables:
        _delete_keys(db, "suggest_keys", "doc_id IN (SELECT doc_id FROM gone)", (), rec, rel)
    db.commit()

    if "wiki_trgm" in tables:
        if rec is not None:
            rec.touch_fts(rel, "wiki_trgm", [u[0] for u in upserted.values()] + list(deleted_dids))
        for _pid, (did, title, _lead, _aliases) in upserted.items():
            db.execute("DELETE FROM wiki_trgm WHERE rowid = ?", (did,))
            if title:
                db.execute("INSERT INTO wiki_trgm (rowid, t) VALUES (?, ?)", (did, trgm.padded(title)))
            counts["trgm_updated"] += 1
            if counts["trgm_updated"] % 100_000 == 0:
                db.commit()
                log(f"lookup: {counts['trgm_updated']:,} trigram rows")
        for did in deleted_dids:
            db.execute("DELETE FROM wiki_trgm WHERE rowid = ?", (did,))

    db.commit()
    db.close()
    if rec is not None:
        rec.seal(rel)
    if nidx is not None:
        nidx.apply(nidx.removed, inserted_names)
        nidx.save(lookup_path)
    return counts


def _update_pictures(pic_path: str, deleted_dids: list[int], release_id: str, rec=None) -> dict:
    if not os.path.exists(pic_path):
        return {"skipped": "missing pictures.sqlite"}
    rel = _rel(rec, pic_path) if rec is not None else None
    if rec is not None:
        rec.begin(rel)
    db = sqlite3.connect(pic_path)
    tables = _table_names(db)
    removed = 0
    if "pictures" in tables:
        for did in deleted_dids:
            removed += _delete_keys(db, "pictures", "doc_id = ?", (did,), rec, rel)
    _set_meta(db, "built_release", release_id, rec, rel)
    db.commit()
    db.close()
    if rec is not None:
        rec.seal(rel)
    return {"removed": removed}


def purge_tombstoned(rel_dir: str, rec=None) -> dict:
    """Rows of every other SQLite file that still name a doc_id the registry has tombstoned (facts, lists, pictures, ...):
    update_apply.check_tombstones refuses a release that keeps them (rc16's first package: facts.sqlite.facts, 30,564 rows).
    A file that needs a delete is first given its own copy: it may be a hard link to the previous release's file."""
    reg = sqlite3.connect(f"file:{os.path.join(rel_dir, 'registry.sqlite')}?mode=ro", uri=True)
    tomb = [(r[0],) for r in reg.execute("SELECT doc_id FROM tombstones")] if "tombstones" in _table_names(reg) else []
    reg.close()
    out: dict = {}
    if not tomb:
        return out
    for dp, dirs, fns in os.walk(rel_dir):
        dirs.sort()
        for fn in sorted(fns):
            path = os.path.join(dp, fn)
            if not fn.endswith(".sqlite") or os.path.samefile(path, os.path.join(rel_dir, "registry.sqlite")):
                continue
            rel = os.path.relpath(path, rel_dir).replace(os.sep, "/")

            def hits(db):
                plain, _r, _f, _s = uc.sqlite_objects(db)
                db.execute("CREATE TEMP TABLE _tomb (id INTEGER PRIMARY KEY)")
                db.executemany("INSERT INTO _tomb VALUES (?)", tomb)
                found = {}
                for t in plain:
                    if "doc_id" in [r[1] for r in db.execute(f"PRAGMA table_info({uc._q(t)})")]:
                        n = db.execute(f"SELECT count(*) FROM {uc._q(t)} WHERE doc_id IN (SELECT id FROM _tomb)").fetchone()[0]
                        if n:
                            found[t] = n
                return found

            db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            found = hits(db)
            db.close()
            if not found:
                continue
            if rec is not None:
                rec.begin(rel)
            if os.stat(path).st_nlink > 1:
                uc.copy_file(path, path + ".own")
                os.replace(path + ".own", path)
                if rec is not None:
                    rec.baseline(rel)
            db = sqlite3.connect(path)
            db.execute("CREATE TEMP TABLE _tomb (id INTEGER PRIMARY KEY)")
            db.executemany("INSERT INTO _tomb VALUES (?)", tomb)
            for t in found:
                _delete_keys(db, t, "doc_id IN (SELECT id FROM _tomb)", (), rec, rel)
            db.commit()
            db.close()
            if rec is not None:
                rec.seal(rel)
            out[rel] = found
    return out


def purge_dangling_related(rel_dir: str, rec=None) -> dict:
    """The cards of lookup.sqlite whose "r" list (related articles) names a page the registry no longer has: the id is dropped from the list.
    _update_lookup deletes the card of a tombstoned article and purge_tombstoned the rows that name it, but another article's card holds the id inside
    its JSON, so the card kept naming it (1,418 cards in the w20261126 release; a search for "indonesia" answered 503). What the cards get is what
    build.py's c_rel gives a base release: only articles that exist. The card is written back the way _update_lookup writes one, and the change set
    is told, so the answers that read it are looked at. A file shared with the previous release by a hard link is copied first.
    -> {"cards": n, "ids": n} (empty when nothing was dangling)."""
    bad = dc.dangling_related(rel_dir)
    if not bad:
        return {}
    path = os.path.join(rel_dir, "lookup.sqlite")
    rel = _rel(rec, path) if rec is not None else None
    if rec is not None:
        rec.begin(rel)
    if os.stat(path).st_nlink > 1:
        uc.copy_file(path, path + ".own")
        os.replace(path + ".own", path)
        if rec is not None:
            rec.baseline(rel)
    db = sqlite3.connect(path)
    n = 0
    for did, gone in bad.items():
        row = db.execute("SELECT c FROM cards WHERE doc_id = ?", (did,)).fetchone()
        obj = json.loads(zlib.decompress(row[0]))
        obj["r"] = [i for i in obj.get("r", []) if i not in set(gone)]
        if not obj["r"]:
            del obj["r"]
        db.execute("INSERT OR REPLACE INTO cards VALUES (?, ?)", (did, zlib.compress(json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode(), 6)))
        if rec is not None:
            rec.touch(rel, "cards", [(did,)])
        n += 1
        if n % 100_000 == 0:
            db.commit()
    db.commit()
    db.close()
    if rec is not None:
        rec.seal(rel)
    return {"cards": n, "ids": len({i for v in bad.values() for i in v})}


# The references that name another article (not the row's own key) and may be NULL: the base build leaves them NULL when the article does not exist
# (tools/sqlite_lookups/build.py: a scalar sub-select that finds no article; facts_build.py vdoc likewise). (file, table, column).
_NULLABLE_DOC_REFS = (("facts.sqlite", "facts", "vdoc"), ("lookup.sqlite", "accounts", "wiki"), ("lookup.sqlite", "youtube", "wiki"),
                      ("lookup.sqlite", "suggest_items", "wiki"))


def purge_dangling_refs(rel_dir: str, rec=None) -> dict:
    """The other references data_checks.REFERENCES finds dangling after a day (w20261126 held facts.vdoc 2,289, accounts.wiki 1,982,
    suggest_top.docs 373 ids (the first measurement said 267: it read the JSON list wrongly), suggest_items.wiki 81, youtube.wiki 55), each set the way a base build has it:
      facts.vdoc, accounts.wiki, youtube.wiki, suggest_items.wiki   NULL where the article is no longer in the registry
      suggest_top.docs/pos                                          the removed article's id and its position taken out of both lists of the prefix
    The engine already treats every one of these as "no such article" (read from the code, serve/api/facts.py:605, stage_list.py:755,
    lookups_release.py items_rows and the accounts and youtube readers: title() of a missing doc is None and the value is skipped), so the answers do not change; what
    changes is the file, and the change set is told every row. A file shared with the previous release by a hard link is copied first.
    -> {"<file>": {"<table>.<column>": n, ...}} (empty when nothing was dangling)."""
    reg = dc._registry_table(rel_dir)
    if reg is None:
        return {}
    regp = os.path.join(rel_dir, "registry.sqlite")
    out: dict = {}
    files = sorted({f for f, _t, _c in _NULLABLE_DOC_REFS} | {"lookup.sqlite"})
    for f in files:
        path = os.path.join(rel_dir, f)
        if not os.path.isfile(path):
            continue
        refs = [(t, c) for ff, t, c in _NULLABLE_DOC_REFS if ff == f]
        ro = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        ro.execute("ATTACH ? AS r", (f"file:{regp}?mode=ro",))
        found: dict = {}
        top_dead: dict = {}
        try:
            tabs = _table_names(ro)
            for t, c in refs:
                if t in tabs and any(r[1] == c for r in ro.execute(f"PRAGMA main.table_info({uc._q(t)})")):
                    n = ro.execute(f"SELECT count(*) FROM main.{uc._q(t)} AS x WHERE x.{uc._q(c)} IS NOT NULL "
                                   f"AND NOT EXISTS (SELECT 1 FROM r.{reg} WHERE doc_id = x.{uc._q(c)})").fetchone()[0]
                    if n:
                        found[f"{t}.{c}"] = n
            if f == "lookup.sqlite" and "suggest_top" in tabs:
                rows = ro.execute("SELECT prefix, docs, pos FROM suggest_top").fetchall()
                ids = {i for _p, docs, _pos in rows for i in json.loads(docs)}
                dead = dc._dead_ids(ro, ids, f"SELECT doc_id FROM r.{reg}") if ids else set()
                if dead:
                    top_dead = {p: (json.loads(docs), json.loads(pos)) for p, docs, pos in rows if any(i in dead for i in json.loads(docs))}
                    found["suggest_top.docs"] = len(dead)
        finally:
            ro.close()
        if not found:
            continue
        rel = _rel(rec, path) if rec is not None else f
        if rec is not None:
            rec.begin(rel)
        if os.stat(path).st_nlink > 1:
            uc.copy_file(path, path + ".own")
            os.replace(path + ".own", path)
            if rec is not None:
                rec.baseline(rel)
        db = sqlite3.connect(f"file:{path}", uri=True)
        db.execute("ATTACH ? AS r", (f"file:{regp}?mode=ro",))
        for key in list(found):
            if key == "suggest_top.docs":
                continue
            t, c = key.split(".")
            pk = uc._cols(db, t)[1]
            sel = ", ".join(uc._q(x) for x in pk) if pk else None
            where = f"{uc._q(c)} IS NOT NULL AND NOT EXISTS (SELECT 1 FROM r.{reg} WHERE doc_id = {uc._q(t)}.{uc._q(c)})"
            if rec is not None and not pk:
                rec.uncovered(rel, f"table {t} has no declared primary key")
            if sel and _RETURNING:
                got = db.execute(f"UPDATE {uc._q(t)} SET {uc._q(c)} = NULL WHERE {where} RETURNING {sel}").fetchall()
            elif sel:
                got = db.execute(f"SELECT {sel} FROM {uc._q(t)} WHERE {where}").fetchall()
                db.execute(f"UPDATE {uc._q(t)} SET {uc._q(c)} = NULL WHERE {where}")
            else:
                got = []
                db.execute(f"UPDATE {uc._q(t)} SET {uc._q(c)} = NULL WHERE {where}")
            if rec is not None and got:
                rec.touch(rel, t, got)
        if top_dead:
            dead_all = dc._dead_ids(db, {i for docs, _ in top_dead.values() for i in docs}, f"SELECT doc_id FROM r.{reg}")
            for pfx, (docs, pos) in top_dead.items():
                keep = [(d, q) for d, q in zip(docs, pos) if d not in dead_all]
                db.execute("UPDATE suggest_top SET docs = ?, pos = ? WHERE prefix = ?",
                           (json.dumps([d for d, _ in keep], separators=(",", ":")), json.dumps([q for _, q in keep], separators=(",", ":")), pfx))
            if rec is not None:
                rec.touch(rel, "suggest_top", [(p,) for p in top_dead])
            found["suggest_top.prefixes"] = len(top_dead)
        db.commit()
        db.close()
        if rec is not None:
            rec.seal(rel)
        out[f] = found
    return out


# The licence line of a file add-files.tsv adds, where its folder's line would say something untrue of it: the fp32 reranker is the fine-tuned
# model as trained, not the int8 file beside it (Apache-2.0 asks that a changed file says what was changed).
ADDED_FILE_LICENCES = {"models/rerank-turbo/model.onnx": "Apache-2.0 (jina-reranker-v1-turbo-en, Jina AI; modified: fine-tuned by M8 Software)",
                       "areas.sqlite": "public domain (US Census Bureau cartographic boundary files: county, township and place outlines)"}


def _licence_for(rel: str, prev_licences: dict[str, str]) -> str:
    if rel in prev_licences:
        return prev_licences[rel]
    if rel in ADDED_FILE_LICENCES:
        return ADDED_FILE_LICENCES[rel]
    if rel.startswith("text/wiki/"):
        return prev_licences.get("__text_wiki__", "CC BY-SA 4.0 (Wikipedia text)")
    if rel.startswith("vectors/ivf/"):
        return prev_licences.get("__vectors_ivf__", "Apache-2.0 (nomic-embed-text-v1.5) / CC BY-SA 4.0")
    if rel.startswith("models/"):            # a model file added beside its folder's others (add-files.tsv) is under the folder's licence
        d = rel.rsplit("/", 1)[0] + "/"
        for p in sorted(prev_licences):
            if p.startswith(d):
                return prev_licences[p]
    return prev_licences.get("__default__", "CC0-1.0")


ADD_FILES_NAME = "add-files.tsv"


def read_add_files(state_path: str) -> list:
    """The optional file add-files.tsv beside the state file: one line per file to add to the next release, `PATH IN THE RELEASE<TAB>SOURCE FILE`.
    Absent (the normal case): nothing. It exists for a file a release must gain without a new base: the fp32 reranker models/rerank-turbo/model.onnx
    beside the int8 file (2026-12-09: the program that loads only model.onnx could not start on a release that held only model_int8.onnx).
    A release that already holds the path is left alone, so the file may stay after its day; later releases carry the file by hard link.
    A third column `replace SHA256` swaps a file the release already holds for the source, whose sha256 must be SHA256: the places files with
    the wider index, same rows. Once a release holds that file it is left alone again, so the line too may stay after its day."""
    p = os.path.join(os.path.dirname(os.path.abspath(state_path)), ADD_FILES_NAME)
    if not os.path.isfile(p):
        return []
    out = []
    for line in open(p, encoding="utf-8"):
        line = line.rstrip("\n")
        if not line.strip() or line.startswith("#"):
            continue
        rel, src, *more = [x.strip() for x in line.split("\t")] + ([""] if "\t" not in line else [])
        if not rel or not src or rel.startswith("/") or ".." in rel.split("/") or not os.path.isfile(src):
            raise RuntimeError(f"{p}: bad line {line!r} (PATH IN THE RELEASE<TAB>SOURCE FILE; the source must exist)")
        if not more:
            out.append((rel, src))
            continue
        how, _, sha = more[0].partition(" ")
        if len(more) > 1 or how != "replace" or not re.fullmatch(r"[0-9a-f]{64}", sha.strip()):
            raise RuntimeError(f"{p}: bad line {line!r} (the third column is 'replace SHA256')")
        out.append((rel, src, sha.strip()))
    return out



def add_release_files(rel_dir: str, adds: list) -> list:
    """Copy each (path, source) of read_add_files into the release folder unless the path is already there. A copy, never a link: the source is
    another job's file. -> the paths added."""
    done = []
    for rel, src, *sha in adds:
        dst = os.path.join(rel_dir, *rel.split("/"))
        if os.path.exists(dst):
            # replace: only while the release still holds another file (the size first: the hash is read only for an equal size)
            if not sha or (os.path.getsize(dst) == os.path.getsize(src) and uc.sha256_file(dst) == sha[0]):
                continue
        if sha and uc.sha256_file(src) != sha[0]:
            raise RuntimeError(f"add-files.tsv: {src} is not the file named for {rel} (sha256 differs); nothing replaced")
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        tmp = dst + ".adding.lock"            # the manifest never lists a .lock file, so a copy cut short is not shipped
        shutil.copyfile(src, tmp)
        os.chmod(tmp, 0o444)
        os.replace(tmp, dst)                  # a new inode: the previous release's hard link to the old file is not touched
        done.append(rel)
    return done


def write_release_manifest(rel_dir: str, prev_manifest: dict, release_id: str, sign_key: str | None = None, cache=None) -> tuple[dict, bytes]:
    """cache: an update_common.HashCache, READ ONLY here (never saved: its save keeps only what one run used, and update_pkg's own run owns it): a file
    hard-linked from the previous release has the inode, size and mtime the previous day's package build hashed it under, so it is not read again."""
    prev_licences = {f["path"]: f.get("licence", "") for f in prev_manifest.get("files", []) if f.get("licence")}
    for f in prev_manifest.get("files", []):
        if f["path"].startswith("text/wiki/") and f.get("licence"):
            prev_licences.setdefault("__text_wiki__", f["licence"])
        elif f["path"].startswith("vectors/ivf/") and f.get("licence"):
            prev_licences.setdefault("__vectors_ivf__", f["licence"])
    files = []
    for dp, dirs, fns in os.walk(rel_dir):
        dirs.sort()
        for fn in sorted(fns):
            p = os.path.join(dp, fn)
            rel = os.path.relpath(p, rel_dir).replace(os.sep, "/")
            if rel in ("manifest.json", "manifest.json.sig") or fn.endswith(".lock"):
                continue
            files.append({"path": rel, "bytes": os.path.getsize(p), "sha256": cache.sha256(p) if cache is not None else uc.sha256_file(p),
                          "licence": _licence_for(rel, prev_licences)})
    files.sort(key=lambda x: x["path"])
    m = dict(prev_manifest)
    m.pop("transport", None)
    m["release"] = release_id
    m["created"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    m["files"] = files
    m["total_bytes"] = sum(f["bytes"] for f in files)
    body = json.dumps(m, indent=1, sort_keys=True).encode()
    open(os.path.join(rel_dir, "manifest.json"), "wb").write(body)
    if sign_key:
        open(os.path.join(rel_dir, "manifest.json.sig"), "wb").write(hd.sign(sign_key, body))
    return m, body


def write_package_manifest(pkg_dir: str, from_release: str, to_release: str, sign_key: str | None = None) -> dict:
    """Write hf_dataset-style package.json (and .sig if sign_key) listing every file in the update package."""
    listed = []
    for rel in hd.walk(pkg_dir):
        if rel in ("package.json", "package.json.sig"):
            continue
        p = os.path.join(pkg_dir, *rel.split("/"))
        listed.append({"path": rel, "bytes": os.path.getsize(p), "sha256": uc.sha256_file(p)})
    doc = {"format": hd.PACKAGE_FORMAT, "from_release": from_release, "to_release": to_release, "files": listed}
    body = json.dumps(doc, indent=1, sort_keys=True).encode()
    open(os.path.join(pkg_dir, "package.json"), "wb").write(body)
    if sign_key:
        open(os.path.join(pkg_dir, "package.json.sig"), "wb").write(hd.sign(sign_key, body))
    return doc


def update_release_pointer(pointer_path: str, release_id: str, manifest_sha256: str, from_release: str,
                           pkg_rel_path: str, sign_key: str | None = None) -> dict:
    """Create/update signed latest.json-style pointer registering the new release and row-level update package entry."""
    os.makedirs(os.path.dirname(os.path.abspath(pointer_path)), exist_ok=True)
    if os.path.isfile(pointer_path):
        cur = json.load(open(pointer_path, encoding="utf-8"))
        updates = dict(cur.get("updates") or {})
    else:
        updates = {}
    updates[from_release] = pkg_rel_path
    doc = {"format": hd.LATEST_FORMAT, "release": release_id, "revision": release_id,
           "manifest_sha256": manifest_sha256, "updates": updates}
    body = json.dumps(doc, indent=1, sort_keys=True).encode()
    open(pointer_path, "wb").write(body)
    if sign_key:
        open(pointer_path + ".sig", "wb").write(hd.sign(sign_key, body))
    return doc


def _run_embed_step(cmd_template: str | None, texts_gz: str, vec_dir: str, release_id: str, day: str, n_texts: int) -> dict:
    os.makedirs(vec_dir, exist_ok=True)
    if cmd_template:
        formatted = cmd_template.format(texts=texts_gz, out_dir=vec_dir, release=release_id, day=day)
        _run(shlex.split(formatted), env={"WIKI_DAILY_TEXTS": texts_gz, "WIKI_DAILY_VECS_DIR": vec_dir,
                                          "WIKI_DAILY_RELEASE": release_id, "WIKI_DAILY_DAY": day})
        return {"mode": "custom", "texts": n_texts}
    if n_texts == 0:
        import numpy as np
        np.save(os.path.join(vec_dir, "nomic-0000.ids.npy"), np.zeros((0,), np.int64))
        np.save(os.path.join(vec_dir, "nomic-0000.vecs.npy"), np.zeros((0, uc.DIM_BYTES * 8), np.float16))
        return {"mode": "empty", "texts": 0}
    raise RuntimeError("changed texts require --embed-cmd to generate vectors (nomic-*.ids.npy / nomic-*.vecs.npy)")


def _verify_release_folder(rel_dir: str, workers: int = 4) -> list[str]:
    """Re-verify a finished release folder against its own manifest: every listed file is there with its size and sha256, and
    nothing is unlisted. Returns the problems (empty = it is what its manifest says). Reads every byte once, in parallel."""
    from concurrent.futures import ThreadPoolExecutor
    try:
        m = json.load(open(os.path.join(rel_dir, "manifest.json"), encoding="utf-8"))
    except (OSError, ValueError) as e:
        return [f"{rel_dir}/manifest.json unreadable: {e}"]
    listed = {f["path"]: f for f in m.get("files", [])}
    problems = []

    def one(f):
        p = os.path.join(rel_dir, f["path"])
        if not os.path.isfile(p):
            return f"{f['path']}: missing"
        if os.path.getsize(p) != f["bytes"]:
            return f"{f['path']}: size {os.path.getsize(p)} != {f['bytes']}"
        if uc.sha256_file(p) != f["sha256"]:
            return f"{f['path']}: sha256 differs"
        return None
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        problems += [r for r in ex.map(one, list(listed.values())) if r]
    for dp, _d, fns in os.walk(rel_dir):
        for fn in fns:
            rel = os.path.relpath(os.path.join(dp, fn), rel_dir).replace(os.sep, "/")
            if rel not in listed and rel not in ("manifest.json", "manifest.json.sig") and not fn.endswith(".lock"):
                problems.append(f"{rel}: not in the manifest")
    return problems


def _verify_package_folder(pkg_dir: str) -> list[str]:
    try:
        doc = json.load(open(os.path.join(pkg_dir, "package.json"), encoding="utf-8"))
    except (OSError, ValueError) as e:
        return [f"{pkg_dir}/package.json unreadable: {e}"]
    out = []
    for f in doc.get("files", []):
        p = os.path.join(pkg_dir, *f["path"].split("/"))
        if not os.path.isfile(p) or os.path.getsize(p) != f["bytes"] or uc.sha256_file(p) != f["sha256"]:
            out.append(f"{f['path']}: missing or changed")
    return out


def _py_json(procs, code: str, *args: str) -> dict:
    """Run a snippet of the release tools in a child process (so it can be killed) and read the JSON on its last line."""
    out = procs.run([sys.executable, "-c", _PY_PRELUDE + code, *args])
    return json.loads(out.strip().splitlines()[-1])


# the release tools import psycopg at top level without connecting; where it is not installed they get the same stand-in this file makes
_PY_PRELUDE = ("import sys, types\n"
               "for _d in (%r, %r, %r):\n    sys.path.insert(0, _d)\n"
               "try:\n    import psycopg\nexcept ImportError:\n    _pg = types.ModuleType('psycopg'); _pg.Error = Exception; sys.modules['psycopg'] = _pg\n"
               % (HERE, IMPORTER_DIR, LOOKUP_TOOLS_DIR))
_DATA_CHECKS_SNIPPET = ("import json, data_checks as dc\nr = dc.run(sys.argv[1], sys.argv[2], tuple(sys.argv[3].split(',')), allow_free_pages=True)\n"
                        "print(json.dumps(r, sort_keys=True))\n")
_SELFTEST_SNIPPET = ("import json, os, update_pkg as up, update_common as uc\n"
                     "old, new, pkg, cache = sys.argv[1:5]\n"
                     "mo, _ro = up.load_manifest(old)\nmn, _raw = up.load_manifest(new)\n"
                     "known = set()\n"
                     "if cache and os.path.exists(cache):\n"
                     "    c = uc.HashCache(cache)\n"
                     "    sha = {f['path']: f['sha256'] for f in mo['files']}\n"
                     "    for o in json.load(open(os.path.join(pkg, 'update.json')))['files']:\n"
                     "        if o['op'] == 'sqlite-rows' and o.get('base_content_sha256') and o['path'] in sha and c.content_get(sha[o['path']]) == o['base_content_sha256']:\n"
                     "            known.add(o['path'])\n"
                     "up.selftest_apply(old, new, pkg, mn, None, False, frozenset(known), mo)\n"
                     "print(json.dumps({'ok': True, 'base_known': sorted(known)}))\n")


def run_daily(a, _again: bool = False) -> dict:
    """The daily as stages (daily_stages.py), each with a durable marker: a rerun skips every stage that finished with the same inputs.

    fetch, wikidelta, embed          the day's change set and vectors (made here, or supplied: --delta-dir, --vecs-dir)
    apply-rows                       skeleton copy + registry, lookup, pictures, weekly, purge, in the staging folder
    text-segment, vector-merge       the day's Tantivy segment and the IVF merge
    manifest                         the signed manifest of the assembled folder
    recall-check, data-checks, answers-delta, package, self-test    independent once the folder exists: side by side with --parallel
    finalize                         the folder and the package are renamed into place, only after every check above passed
    answers-carry, pointer, consume-repair   what changes something outside the release: once each
    The release is assembled in <out-release>.building and the package in <out-pkg>.building: a folder at its final name is a finished one."""
    t0 = time.time()
    prev_rel = os.path.abspath(a.prev_release)
    out_rel = os.path.abspath(a.out_release)
    out_pkg = os.path.abspath(a.out_pkg)
    work = os.path.abspath(a.work)
    state_path = os.path.abspath(a.state)
    prev_manifest = json.load(open(os.path.join(prev_rel, "manifest.json"), encoding="utf-8"))
    prev_id = prev_manifest["release"]
    release_id = a.release or f"{prev_id}-w{a.day}"

    stage_root = os.path.join(work, "dry-run" if a.dry_run else release_id)
    delta_dir = os.path.join(stage_root, "delta")
    embed_dir = os.path.join(stage_root, "embed")
    vecs_dir = os.path.join(stage_root, "vecs")
    ans_delta_dir = os.path.join(stage_root, "release-delta")
    changes_dir = os.path.join(stage_root, "changes")
    no_change_set = bool(getattr(a, "no_change_set", False))
    hc = getattr(a, "hash_cache", None)
    hash_cache = None if hc == "off" else os.path.abspath(hc or os.path.join(work, "hash-cache.json"))     # persistent: the work root outlives the day
    os.makedirs(stage_root, exist_ok=True)
    os.makedirs(embed_dir, exist_ok=True)

    log(f"start day={a.day} prev={prev_id} next={release_id} dry_run={a.dry_run}")
    if a.dry_run:
        return _dry_run(a, t0, prev_id, release_id, stage_root, embed_dir, vecs_dir, out_rel, out_pkg, state_path)

    if os.path.realpath(prev_rel) == os.path.realpath(out_rel):
        raise RuntimeError(f"refusing: --prev-release and --out-release are the same folder ({prev_rel}): the release this day builds on is already the one it would write "
                           "(a run killed between moving `current` and writing last-day; the job finishes that bookkeeping itself)")
    st = Stages(os.path.join(stage_root, "stages"), force=[x for x in (getattr(a, "force_stage", None) or []) + os.environ.get("WIKI_DAILY_FORCE", "").split(",") if x], log=log)
    for p in (out_rel, out_pkg):
        if os.path.lexists(p) and not st.started():
            raise RuntimeError(f"refusing: {p} exists and no stage of this run ever wrote it (nothing under {st.dir}); move it away or name another output")
    parallel = max(1, int(getattr(a, "parallel", 1) or 1))
    rel_stage, pkg_stage = out_rel + ".building", out_pkg + ".building"

    def wrote_release(p: str) -> bool:
        """The folder at the final name is the one this day's `manifest` stage wrote: its manifest.json is the one that marker recorded."""
        m = st.read_marker("manifest")
        mp = os.path.join(p, "manifest.json")
        return bool(m) and os.path.isfile(mp) and uc.sha256_file(mp) == m["result"].get("manifest_sha256")

    def wrote_package(p: str) -> bool:
        return st.read_marker("finalize") is not None

    def ensure_building() -> None:
        """A finished release being redone (a stage forced, an input moved): its folder becomes the staging folder again."""
        if os.path.lexists(out_rel) and not os.path.lexists(rel_stage):
            if not wrote_release(out_rel):
                raise RuntimeError(f"refusing to reopen {out_rel}: its manifest is not the one this day's manifest stage recorded")
            os.rename(out_rel, rel_stage)

    # decisions made on the first run of this day and kept: a rerun after the REPAIR-NAMES marker was consumed must not change its mind
    dec_path = os.path.join(st.dir, "decisions.json")
    dec = json.load(open(dec_path)) if os.path.exists(dec_path) else {}
    repair_marker = os.path.join(os.path.dirname(state_path), "REPAIR-NAMES")
    repair_flag = bool(getattr(a, "repair_names", False)) or os.path.exists(repair_marker) or bool(dec.get("repair"))
    if dec.get("repair") != repair_flag:
        write_atomic(dec_path, json.dumps({"repair": repair_flag}))
    if repair_flag:
        log(f"names repair is on for this day ({'--repair-names' if getattr(a, 'repair_names', False) else repair_marker})")

    # ---- the day's change set and vectors
    fetch_info = st.run("fetch", lambda: _stage_fetch(a, work), inputs={"day": a.day, "pages": a.pages, "template": a.incr_url_template,
                                                                       "delta_dir": bool(a.delta_dir), "sha1sums": a.sha1sums})
    if a.delta_dir:
        delta_dir = os.path.abspath(a.delta_dir)
    wd_res = st.run("wikidelta", lambda: _stage_wikidelta(a, st, delta_dir, state_path, fetch_info),
                    inputs={"supplied": ident_dir(delta_dir) if a.delta_dir else None, "day": a.day, "now": a.now, "since": a.since,
                            "hold": a.hold_hours, "deletes": ident_file(a.deletes_file)},
                    after=["fetch"], outputs=[] if a.delta_dir else [delta_dir])
    delta_summary = wd_res["summary"]
    st.rows = sum(int(delta_summary.get(k) or 0) for k in ("change", "new", "deleted"))
    noop_on = bool(getattr(a, "noop_filter", False)) or os.environ.get("WIKI_NOOP_FILTER", "0") == "1"
    after_delta = ["wikidelta"]
    if noop_on:                          # pages whose rows are already as they will be written: no embedding, no row, no change-set key (wiki_noop.py)
        noop_dir = os.path.join(stage_root, "delta-noop")
        noop_info = st.run("noop", lambda: _stage_noop(prev_rel, delta_dir, noop_dir), inputs={"delta": ident_dir(delta_dir)}, after=["wikidelta"], outputs=[noop_dir])
        delta_dir = noop_dir
        after_delta = ["wikidelta", "noop"]
        delta_summary = dict(delta_summary, noop=noop_info)
    texts_gz = os.path.join(embed_dir, "texts.tsv.gz")
    if a.vecs_dir:
        vecs_dir = os.path.abspath(a.vecs_dir)
    embed_info = st.run("embed", lambda: _stage_embed(a, st, delta_dir, texts_gz, vecs_dir, release_id),
                        inputs={"supplied": bool(a.vecs_dir), "cmd": a.embed_cmd}, after=after_delta,
                        outputs=[] if a.vecs_dir else [texts_gz, vecs_dir])

    # ---- assemble the release in its staging folder
    weekly_dir = os.path.abspath(a.weekly_dir) if getattr(a, "weekly_dir", None) else None
    changed_gz, deleted_tsv = os.path.join(delta_dir, "changed.tsv.gz"), os.path.join(delta_dir, "deleted.tsv")

    def apply_rows() -> dict:
        t_step = time.time()
        # the writers tell the change set which rows they touch ( 2.2); update_pkg.py and release_delta.py read it instead of diffing
        rec = None if getattr(a, "no_change_set", False) else uc.ChangeSet(changes_dir, prev_rel, rel_stage)
        _copy_release_skeleton(prev_rel, rel_stage, prev_manifest, rec)
        restamped = stamp_carried_sidecars(rel_stage, release_id)
        log(f"step skeleton copy: {round(time.time() - t_step)} s; restamped {restamped}"); t_step = time.time()
        changed, deleted = _read_delta_files(changed_gz, deleted_tsv)
        reg_info = _update_registry(os.path.join(rel_stage, "registry.sqlite"), changed, deleted, release_id, rec, noop_on)
        log(f"step registry: {round(time.time() - t_step)} s"); t_step = time.time()
        lookup_info = _update_lookup(os.path.join(rel_stage, "lookup.sqlite"), reg_info, release_id, rec,
                                     getattr(a, "names_index", None), os.path.join(prev_rel, "lookup.sqlite"), noop_on)
        log(f"step lookup: {round(time.time() - t_step)} s"); t_step = time.time()
        names_repair = None
        if repair_flag:         # one-time repair, riding on this day: the package carries its row diff
            names_repair = repair_names(os.path.join(rel_stage, "lookup.sqlite"), os.path.join(rel_stage, "registry.sqlite"))
            log(f"step names repair: {round(time.time() - t_step)} s"); t_step = time.time()
        pic_info = _update_pictures(os.path.join(rel_stage, "pictures.sqlite"), reg_info["deleted_dids"], release_id, rec)
        weekly_info = None
        if weekly_dir:   # the weekly page views, sitelinks and facts (wiki_weekly.py): never fails the day
            try:
                import wiki_weekly
                weekly_info = wiki_weekly.apply(rel_stage, prev_rel, release_id, weekly_dir)
            except Exception as e:           # the hard-linked signals.bin / facts.sqlite of the previous release stay
                weekly_info = {"failed": f"{type(e).__name__}: {str(e)[:300]}"}
                log(f"WEEKLY FAILED (the day's build goes on with last week's numbers): {weekly_info['failed']}")
            log(f"step weekly: {round(time.time() - t_step)} s"); t_step = time.time()
        purged = purge_tombstoned(rel_stage, rec)
        related = purge_dangling_related(rel_stage, rec)
        if related:
            purged = {**purged, "related": related}
        refs = purge_dangling_refs(rel_stage, rec)
        if refs:
            purged = {**purged, "refs": refs}
        log(f"step pictures + purge of deleted ids: {round(time.time() - t_step)} s; {purged}"); t_step = time.time()
        changes_info = None
        if rec is not None:           # the change set is finalized in the stage that wrote the files; the folder is read by the package stage (and answers delta)
            changes_info = rec.finalize()
            log(f"step change set: {round(time.time() - t_step)} s; files {sorted(changes_info['files'])}; not vouched for {changes_info['skipped']}")
        return {"registry": reg_info["stats"], "lookup": lookup_info, "names_repair": names_repair, "pictures": pic_info, "weekly": weekly_info,
                "purged": purged, "restamped": restamped, "change_set": changes_info and {"files": sorted(changes_info["files"]), "skipped": changes_info["skipped"]}}

    ar = st.run("apply-rows", apply_rows, inputs={"prev_manifest": ident_file(os.path.join(prev_rel, "manifest.json")), "release": release_id,
                                                  "repair": repair_flag, "weekly": ident_dir(weekly_dir), "change_set": not no_change_set,
                                                  "names_index": bool(getattr(a, "names_index", None)), **({"noop": True} if noop_on else {})},
                after=after_delta, outputs=[rel_stage, (out_rel, wrote_release), changes_dir])
    if st.status["apply-rows"] == "hit" and (ar.get("weekly") or {}).get("failed"):
        # the shell reads this line from build.log to leave the week unapplied: a resumed run does not log it again by itself
        log(f"WEEKLY FAILED (the day's build goes on with last week's numbers): {ar['weekly']['failed']}")

    def text_segment() -> dict:
        ensure_building()
        t_step = time.time()
        os.makedirs(os.path.join(rel_stage, "text"), exist_ok=True)
        st.procs.run([sys.executable, os.path.join(HERE, "wiki_text_delta.py"), "apply",
                      os.path.join(prev_rel, "text", "wiki"), os.path.join(rel_stage, "text", "wiki"),
                      "--prev-registry", os.path.join(prev_rel, "registry.sqlite"),
                      "--registry", os.path.join(rel_stage, "registry.sqlite"),
                      "--changed", changed_gz, "--deleted", deleted_tsv,
                      "--release", release_id, "--max-segments", str(a.max_segments)]
                     + (["--tantivy-structure", a.tantivy_structure] if getattr(a, "tantivy_structure", None) else []))
        uc.tv_sort_segments(os.path.join(rel_stage, "text", "wiki"))
        log(f"step text delta: {round(time.time() - t_step)} s")
        return {}
    st.run("text-segment", text_segment, inputs={"max_segments": a.max_segments, "tantivy_structure": getattr(a, "tantivy_structure", None)},
           after=["apply-rows"], outputs=[os.path.join(rel_stage, "text", "wiki")])

    if a.wait_vecs and a.vecs_dir:                 # the embeddings are still being made elsewhere: the text step ran meanwhile, wait here
        t_wait = time.time()
        while not os.path.exists(os.path.join(vecs_dir, "manifest.json")):
            if time.time() - t_wait > 4 * 3600:
                raise RuntimeError(f"{vecs_dir}/manifest.json did not appear in 4 h")
            time.sleep(20)
        log(f"embeddings ready after {round(time.time() - t_wait)} s of waiting")

    def vector_merge() -> dict:
        ensure_building()
        t_step = time.time()
        os.makedirs(os.path.join(rel_stage, "vectors"), exist_ok=True)
        cmd = [sys.executable, os.path.join(HERE, "wiki_ivf_delta.py"), "merge",
               os.path.join(prev_rel, "vectors", "ivf"), os.path.join(rel_stage, "vectors", "ivf"), release_id,
               "--vectors", vecs_dir, "--changed", changed_gz, "--deleted", deleted_tsv, "--merges-limit", str(a.merges_limit)]
        if a.no_drift_check:
            cmd.append("--no-drift-check")
        st.procs.run(cmd)
        log(f"step vector merge: {round(time.time() - t_step)} s")
        return {}
    st.run("vector-merge", vector_merge, inputs={"vecs": ident_dir(vecs_dir), "merges_limit": a.merges_limit, "no_drift_check": bool(a.no_drift_check)},
           after=["text-segment", "embed"], outputs=[os.path.join(rel_stage, "vectors", "ivf")])

    def manifest() -> dict:
        ensure_building()
        t_step = time.time()
        cache = uc.HashCache(hash_cache) if hash_cache and os.path.exists(hash_cache) else None
        added = add_release_files(rel_stage, read_add_files(a.state))
        if added:
            log(f"step manifest: added to the release (add-files.tsv): {' '.join(added)}")
        _m, mbody = write_release_manifest(rel_stage, prev_manifest, release_id, a.sign, cache)
        log(f"step manifest hashes: {cache.hits if cache else 0} from the cache, {cache.misses if cache else 'all'} read")
        log(f"step manifest: {round(time.time() - t_step)} s")
        return {"manifest_sha256": uc.sha256_bytes(mbody), "files": len(_m["files"])}
    man = st.run("manifest", manifest, inputs={"sign": a.sign and ("signer" if a.sign.startswith("signer:") else "key"), "release": release_id},
                 after=["vector-merge"])

    # ---- independent once the folder exists: the recall check, the data checks, the answers delta, the package and its self-test
    def recall_check() -> dict:
        ensure_building()
        if a.no_recall_check:
            return {"skipped": True}
        t_step = time.time()
        rout = st.procs.run([sys.executable, os.path.join(HERE, "wiki_ivf_delta.py"), "recall", os.path.join(rel_stage, "vectors", "ivf"),
                             "--queries", str(a.recall_queries), "--min-recall", str(a.min_recall)])
        log(f"step recall check: {round(time.time() - t_step)} s")
        return json.loads(rout.strip().splitlines()[-1])

    def data_checks() -> dict:
        ensure_building()
        t_step = time.time()
        # The same data checks as a full release (sqlguard on every SQLite file, regdiff against the previous registry with everything but the
        # articles unchanged, release_v1 check --tranco-free), on the assembled folder, before it becomes the release. "enforce" (default)
        # refuses the day; "warn" records the findings and goes on (a switch for the first run on a box, never the rule).
        info = _py_json(st.procs, _DATA_CHECKS_SNIPPET, rel_stage, prev_rel, ",".join(dc.DAILY_UNCHANGED))
        info["mode"] = a.data_checks
        log(f"step data checks: {round(time.time() - t_step)} s; ok={info['ok']} mode={a.data_checks}")
        if not info["ok"]:
            msg = "; ".join(info["problems"][:8])
            if a.data_checks == "enforce":
                raise RuntimeError(f"the data checks refuse {release_id} ({len(info['problems'])} problems): {msg}")
            log(f"DATA CHECKS FAILED (mode warn, the day goes on): {msg}")
        for w in info.get("ref_warnings", []):             #: references the checks know are dangling (data_checks.REF_WARN) or could not look at: logged every day, never silent
            log(f"DATA CHECK WARNING: {w}")
        return {**{k: info[k] for k in ("ok", "mode", "problems", "seconds")}, "ref_warnings": info.get("ref_warnings", [])}

    store_abs = os.path.abspath(a.store) if a.store else None

    def answers_delta() -> dict:
        ensure_building()
        # Phase 4 stored-answers release delta (reads the store; what changes it, carry and prune, waits for finalize)
        st.procs.run([sys.executable, os.path.join(TWIN_DIR, "release_delta.py"), "delta", prev_rel, rel_stage, ans_delta_dir]
                     + ([] if no_change_set else ["--rows-from", changes_dir]))
        rd_report = json.load(open(os.path.join(ans_delta_dir, "delta.json"), encoding="utf-8"))
        info = None
        equal_path = os.path.abspath(a.equal) if a.equal else None
        if store_abs:
            if rd_report.get("index_changed") and a.engine_api and equal_path is None:
                equal_path = os.path.join(ans_delta_dir, "equal.txt")
                st.procs.run([sys.executable, os.path.join(TWIN_DIR, "release_delta.py"), "recheck",
                              "--store", store_abs, "--release", prev_id, "--api", a.engine_api, "--out", equal_path])
            keys_out = os.path.join(ans_delta_dir, "affected_keys.tsv")
            aff_cmd = [sys.executable, os.path.join(TWIN_DIR, "release_delta.py"), "affected",
                       "--store", store_abs, "--old-release", prev_id, "--delta", ans_delta_dir, "--keys-out", keys_out]
            if a.answers_tokens_only:
                aff_cmd.append("--tokens-only")
            elif equal_path and os.path.isfile(equal_path):
                aff_cmd += ["--equal", equal_path]
            aff_bin = os.path.join(ans_delta_dir, "affected.bin")      # the hop's own affected names: update_pkg.py puts it in the package
            aff_cmd += ["--hashes-out", aff_bin]
            info = json.loads(st.procs.run(aff_cmd).strip().splitlines()[-1])
            info["affected_keys_file"] = keys_out
            info["affected_bin"] = aff_bin
            info["equal"] = equal_path
        return {"release_delta": rd_report, "store_affected": info}

    def package() -> dict:
        ensure_building()
        aff = (st.results.get("answers-delta") or {}).get("store_affected") or {}
        pkg_cmd = [sys.executable, os.path.join(HERE, "update_pkg.py"), "build", prev_rel, rel_stage, pkg_stage, "--no-selftest"]
        if not no_change_set:             # the stats the change set recorded are those of rel_stage (this folder, before its rename): the same files here
            pkg_cmd += ["--rows-from", changes_dir] + (["--no-verify-rows"] if getattr(a, "no_verify_rows", False) else [])
        if hash_cache:
            pkg_cmd += ["--hash-cache", hash_cache]
        if aff.get("affected_bin"):
            pkg_cmd += ["--affected", aff["affected_bin"]]       # every daily hop carries its affected names
        if repair_flag:                       # the names repair rewrites most lookup rows: ship the file, not a row diff that needs >11 GB
            pkg_cmd += ["--whole-sqlite", "lookup.sqlite"]
        if a.sign:
            pkg_cmd += ["--sign", _sign_spec(a.sign)]
        pkg_info = json.loads(st.procs.run(pkg_cmd).strip().splitlines()[-1])
        pkg_manifest = write_package_manifest(pkg_stage, prev_id, release_id, a.sign)
        return {"update_pkg": pkg_info, "package_files": len(pkg_manifest["files"])}

    def self_test() -> dict:
        ensure_building()
        if a.no_selftest:
            return {"skipped": True}
        pkg_now = pkg_stage if os.path.isdir(pkg_stage) else out_pkg
        # phase 2's fast self-test ( 2.3): the copy of the old release carries a record that its files were just proved, and a SQLite file whose base
        # content hash the cache holds is not re-hashed as a base. update_pkg.py build --no-selftest left the cache and update.json it needs.
        st.procs.run([sys.executable, "-c", _PY_PRELUDE + _SELFTEST_SNIPPET, prev_rel, rel_stage, pkg_now, hash_cache or ""])
        return {"ok": True}

    base = {"after": ["manifest"]}
    chain_delta = [dict(name="answers-delta", fn=answers_delta, inputs={"store": bool(store_abs), "tokens_only": bool(a.answers_tokens_only),
                                                                        "equal": a.equal, "engine_api": a.engine_api, "prev": prev_id,
                                                                        "change_set": not no_change_set},
                        outputs=[ans_delta_dir], **base)]
    pk_in = {"repair": repair_flag, "sign": bool(a.sign), "no_selftest": bool(a.no_selftest), "change_set": not no_change_set,
             "verify_rows": not getattr(a, "no_verify_rows", False)}
    pkg_stages = [dict(name="package", fn=package, inputs=pk_in, after=["manifest"] + (["answers-delta"] if store_abs else []), outputs=[pkg_stage, (out_pkg, wrote_package)]),
                  dict(name="self-test", fn=self_test, inputs={"no_selftest": bool(a.no_selftest)}, after=["package"])]
    chains = [[dict(name="recall-check", fn=recall_check, inputs={"skip": bool(a.no_recall_check), "queries": a.recall_queries, "min": a.min_recall},
                    **base)],
              [dict(name="data-checks", fn=data_checks, inputs={"mode": a.data_checks}, **base)]]
    if store_abs:
        chains.append(chain_delta + pkg_stages)         # the package takes affected.bin from the answers delta
    else:
        chains += [chain_delta, pkg_stages]
    st.run_group(chains, workers=parallel)

    # ---- the folder and the package take their final names: only a release every check passed is ever at its final name
    def finalize() -> dict:
        if os.path.lexists(rel_stage):
            for root, _dirs, files in os.walk(rel_stage):         # every file readable by an engine that does not run as root (the home engine
                for fn in files:                                  # runs as 1000): the text index writer leaves .managed.json at 0600
                    fp = os.path.join(root, fn)
                    s = os.stat(fp, follow_symlinks=False)
                    if not (s.st_mode & 0o004) and os.path.isfile(fp) and not os.path.islink(fp):
                        os.chmod(fp, s.st_mode | 0o444)
            os.makedirs(os.path.dirname(out_rel), exist_ok=True)
            os.rename(rel_stage, out_rel)
        if os.path.lexists(pkg_stage):
            os.makedirs(os.path.dirname(out_pkg), exist_ok=True)
            os.rename(pkg_stage, out_pkg)
        if not os.path.isfile(os.path.join(out_rel, "manifest.json")) or not os.path.isfile(os.path.join(out_pkg, "update.json")):
            raise RuntimeError(f"finalize: {out_rel} or {out_pkg} is not there after the rename")
        return {"release": out_rel, "package": out_pkg}
    st.run("finalize", finalize, inputs={"release": release_id},
           after=["manifest", "recall-check", "data-checks", "answers-delta", "package", "self-test"])
    if st.status["finalize"] == "hit":
        # a finished release found again (a rerun): re-verify it against its manifest before it is reused
        t_v = time.time()
        bad = _verify_release_folder(out_rel) + _verify_package_folder(out_pkg)
        if bad:
            if _again:
                raise RuntimeError(f"{out_rel} fails its own manifest after a rebuild: {bad[:3]}")
            log(f"the finished {release_id} does not match its manifest ({len(bad)} problems, first: {bad[:2]}): rebuilding it from the first stage")
            shutil.rmtree(out_rel, ignore_errors=True)
            shutil.rmtree(out_pkg, ignore_errors=True)
            for f in os.listdir(st.dir):
                if f.endswith(".json") and f != "decisions.json":
                    os.unlink(os.path.join(st.dir, f))
            return run_daily(a, _again=True)
        log(f"finished {release_id} found and verified against its manifest in {round(time.time() - t_v)} s: reused")

    # ---- what changes something outside the release, once each
    ad = st.results["answers-delta"]
    store_info = ad["store_affected"]

    def answers_carry() -> dict:
        if not store_abs:
            return {}
        info: dict = {}
        if a.carry_answers:
            if not a.eng:
                raise RuntimeError("--carry-answers requires --eng FP")
            rcmd = [sys.executable, os.path.join(TWIN_DIR, "release_delta.py"), "carry",
                    "--store", store_abs, "--old-release", prev_id, "--new-release", release_id,
                    "--delta", ans_delta_dir, "--eng", a.eng]
            if a.answers_tokens_only:
                rcmd.append("--tokens-only")
            elif store_info.get("equal") and os.path.isfile(store_info["equal"]):
                rcmd += ["--equal", store_info["equal"]]
            info["carry"] = json.loads(st.procs.run(rcmd).strip().splitlines()[-1])
        # The delta is done: the store's rows of releases before the previous one are no longer read by the next delta (it
        # reads `release_id`, restamped from `prev_id`). A failure here is logged, never a failed build (DB-09).
        try:
            info["prune"] = json.loads(st.procs.run([sys.executable, os.path.join(TWIN_DIR, "release_delta.py"), "prune", "--store", store_abs,
                                                     "--keep", release_id, prev_id]).strip().splitlines()[-1])
            log(f"store prune: {info['prune']}")
        except Exception as e:  # noqa: BLE001 - housekeeping
            info["prune"] = {"pruned": False, "why": f"{type(e).__name__}: {e}"[:300]}
            log(f"store prune failed (the build goes on): {info['prune']['why']}")
        return info
    carry = st.run("answers-carry", answers_carry, inputs={"store": bool(store_abs), "carry": bool(a.carry_answers), "eng": a.eng,
                                                           "tokens_only": bool(a.answers_tokens_only), "prev": prev_id}, after=["finalize"], once=True)
    if carry:
        store_info = dict(store_info or {}, **carry)

    def pointer() -> dict:
        if not a.updates_manifest:
            return {}
        return {"pointer": update_release_pointer(os.path.abspath(a.updates_manifest), release_id, man["manifest_sha256"], prev_id,
                                                  f"updates/{prev_id}", a.sign)}
    pointer_info = st.run("pointer", pointer, inputs={"path": a.updates_manifest, "manifest": man["manifest_sha256"]}, after=["finalize"], once=True).get("pointer")

    def consume_repair() -> dict:
        if repair_flag and os.path.exists(repair_marker):      # consumed: the next day does not repair again
            os.replace(repair_marker, f"{repair_marker}.done-{release_id}")
        return {}
    st.run("consume-repair", consume_repair, inputs={"repair": repair_flag}, after=["pointer"], once=True)

    pk = st.results["package"]
    result = {
        "dry_run": False, "day": a.day, "prev_release": prev_id, "release": release_id,
        "fetch": fetch_info, "wikidelta": delta_summary, "embed": embed_info,
        "registry": ar["registry"], "lookup": ar["lookup"], "names_repair": ar["names_repair"], "pictures": ar["pictures"], "weekly": ar["weekly"],
        "data_checks": st.results["data-checks"],
        "ivf_recall": st.results["recall-check"], "release_delta": ad["release_delta"], "store_affected": store_info,
        "update_pkg": pk["update_pkg"], "package_files": pk["package_files"],
        "updates_manifest": pointer_info, "seconds": round(time.time() - t0, 2),
        "stages": [{"stage": e["stage"], "status": e["status"], "seconds": e["seconds"]} for e in st.entries()],
    }
    write_atomic(os.path.join(stage_root, "daily-summary.json"), json.dumps(result, indent=1, sort_keys=True) + "\n")
    log(f"done day={a.day} release={release_id} pkg_bytes={pk['update_pkg']['package_bytes']}")
    return result


def _stage_fetch(a, work: str) -> dict:
    if a.delta_dir:                       # a change set made elsewhere (rc16: the catch-up + the daily runs, wikidelta.py combine)
        return {"skipped": "delta-dir", "path": None}
    return fetch_incremental(a.pages, a.day, a.incr_url_template, os.path.join(work, "incr", a.day), a.sha1sums, False)


def _stage_wikidelta(a, st, delta_dir: str, state_path: str, fetch_info: dict) -> dict:
    if not a.delta_dir:
        wd_py = getattr(a, "wikidelta_python", None) or sys.executable
        incr_cmd = [wd_py, os.path.join(IMPORTER_DIR, "wikidelta.py"), "incr",
                    "--state", state_path, "--out", delta_dir, "--pages", fetch_info["path"],
                    "--day", a.day, "--hold-hours", str(a.hold_hours), "--procs", str(a.procs)]
        if a.now:
            incr_cmd += ["--now", a.now]
        if a.since:
            incr_cmd += ["--since", a.since]
        if a.deletes_file:
            incr_cmd += ["--deletes-file", os.path.abspath(a.deletes_file)]
        if a.no_api:
            incr_cmd.append("--no-api")
        st.procs.run(incr_cmd)
    both = wd.delta_overlap(delta_dir)          # a page in both files cannot be applied (day 20261126 failed 8 minutes in, after the registry): refuse now
    if both:
        raise RuntimeError(f"{len(both)} pages are in both changed.tsv.gz and deleted.tsv of {delta_dir} (first: {both[:5]}): a page gone at the end of the "
                           f"window has no row to apply; repair the change set with: wikidelta.py reconcile --delta {delta_dir}")
    return {"summary": json.load(open(os.path.join(delta_dir, "summary.json"), encoding="utf-8"))}


def _stage_noop(prev_rel: str, delta_dir: str, noop_dir: str) -> dict:
    """wiki_noop.py: the delta folder with the op of every page whose rows the previous release already holds as `text_only`."""
    cls = wiki_noop.classify(prev_rel, os.path.join(delta_dir, "changed.tsv.gz"), article_names, trgm.pg_lower, (N_TITLE, N_ALIAS), CARD_LEAD_CHARS)
    res = wiki_noop.write_filtered(delta_dir, noop_dir, cls["text_only"])
    info = {"candidates": cls["candidates"], "text_only": len(cls["text_only"]), "reasons": cls["reasons"], **res}
    log(f"no-op filter: {info}")
    json.dump(info, open(os.path.join(noop_dir, "noop.json"), "w"), sort_keys=True)
    return info


def _stage_embed(a, st, delta_dir: str, texts_gz: str, vecs_dir: str, release_id: str) -> dict:
    if a.vecs_dir:                        # embeddings made elsewhere (rc16: wiki_embed_rent.py on one RunPod GPU)
        return {"skipped": "vecs-dir", "dir": vecs_dir}
    st.procs.run([sys.executable, os.path.join(HERE, "wiki_ivf_delta.py"), "texts", os.path.join(delta_dir, "changed.tsv.gz"), texts_gz])
    return _run_embed_step(a.embed_cmd, texts_gz, vecs_dir, release_id, a.day, _count_gz_lines(texts_gz))


def _dry_run(a, t0, prev_id, release_id, stage_root, embed_dir, vecs_dir, out_rel, out_pkg, state_path) -> dict:
    """--dry-run: plan only; a scratch copy of the state with --no-commit, nothing at the outputs, no marker."""
    delta_dir = os.path.join(stage_root, "delta")
    fetch_info = ({"skipped": "delta-dir", "path": None} if a.delta_dir else
                  fetch_incremental(a.pages, a.day, a.incr_url_template, os.path.join(os.path.abspath(a.work), "incr", a.day), a.sha1sums, True))
    use_state = os.path.join(stage_root, "state-copy.sqlite")
    shutil.copyfile(state_path, use_state)
    texts_gz = os.path.join(embed_dir, "texts.tsv.gz")
    n_texts = None
    if a.delta_dir:
        delta_dir = os.path.abspath(a.delta_dir)
        delta_summary = json.load(open(os.path.join(delta_dir, "summary.json"), encoding="utf-8"))
        _run([sys.executable, os.path.join(HERE, "wiki_ivf_delta.py"), "texts", os.path.join(delta_dir, "changed.tsv.gz"), texts_gz])
        n_texts = _count_gz_lines(texts_gz)
    elif not fetch_info.get("would_download"):
        wd_py = getattr(a, "wikidelta_python", None) or sys.executable
        incr_cmd = [wd_py, os.path.join(IMPORTER_DIR, "wikidelta.py"), "incr", "--state", use_state, "--out", delta_dir, "--pages", fetch_info["path"],
                    "--day", a.day, "--hold-hours", str(a.hold_hours), "--procs", str(a.procs), "--no-commit"]
        if a.now:
            incr_cmd += ["--now", a.now]
        if a.since:
            incr_cmd += ["--since", a.since]
        if a.deletes_file:
            incr_cmd += ["--deletes-file", os.path.abspath(a.deletes_file)]
        if a.no_api:
            incr_cmd.append("--no-api")
        _run(incr_cmd)
        delta_summary = json.load(open(os.path.join(delta_dir, "summary.json"), encoding="utf-8"))
        _run([sys.executable, os.path.join(HERE, "wiki_ivf_delta.py"), "texts", os.path.join(delta_dir, "changed.tsv.gz"), texts_gz])
        n_texts = _count_gz_lines(texts_gz)
    else:
        delta_summary = {"skipped_parse": "dry_run_remote_not_fetched"}
    report = {
        "dry_run": True, "day": a.day, "prev_release": prev_id, "release": release_id,
        "fetch": fetch_info, "wikidelta": delta_summary, "embed_texts": n_texts,
        "planned": {
            "embed_cmd": a.embed_cmd.format(texts=texts_gz, out_dir=vecs_dir, release=release_id, day=a.day) if a.embed_cmd else None,
            "out_release": out_rel, "out_pkg": out_pkg,
            "store": os.path.abspath(a.store) if a.store else None,
            "updates_manifest": os.path.abspath(a.updates_manifest) if a.updates_manifest else None,
        },
        "seconds": round(time.time() - t0, 2),
    }
    log(f"dry-run complete: {json.dumps(report, sort_keys=True)}")
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    rs = sub.add_parser("stamp-sidecars", help="stamp the carried-over sidecars of an assembled release and rewrite its manifest")
    rs.add_argument("rel_dir"); rs.add_argument("--sign")
    pg = sub.add_parser("purge", help="remove rows that name a tombstoned doc_id from every SQLite file of a built release, and rewrite its manifest")
    pg.add_argument("rel_dir")
    pg.add_argument("--sign")
    r = sub.add_parser("run", help="run one daily incremental Wikipedia update end to end")
    r.add_argument("--day", required=True, help="incremental dump day YYYYMMDD")
    r.add_argument("--state", required=True, help="wikidelta state sqlite path")
    r.add_argument("--prev-release", required=True, help="previous release directory")
    r.add_argument("--out-release", required=True, help="output release directory (must not exist)")
    r.add_argument("--out-pkg", required=True, help="output update package directory (must not exist)")
    r.add_argument("--work", required=True, help="scratch/work directory for fetched dumps, change set, vectors, delta")
    r.add_argument("--release", help="new release id (default: <prev_release>-w<day>)")
    r.add_argument("--pages", help="local path, file://, cmd:, or http(s):// incremental XML(.bz2)")
    r.add_argument("--incr-url-template", default=INCR_URL_TEMPLATE)
    r.add_argument("--sha1sums", help="optional Wikimedia sha1sums file/URL to verify download")
    r.add_argument("--deletes-file", help="optional TSV (page_id TAB title) of deletions instead of Wikimedia API")
    r.add_argument("--no-api", action="store_true", help="skip live Wikimedia API calls (alias text / delete log)")
    r.add_argument("--weekly-dir", help="a prepared weekly folder (wiki_weekly.py prepare): page views, sitelinks and facts "
                                        "are refreshed in this day's release; a failure there leaves them as they were")
    r.add_argument("--hold-hours", type=float, default=8.0, help="vandalism hold window in hours (default 8)")
    r.add_argument("--now", help="ISO UTC reference time for hold cutoff (default: current UTC)")
    r.add_argument("--since", help="ISO UTC start of delete-log window")
    r.add_argument("--procs", type=int, default=max(1, (os.cpu_count() or 2) - 2))
    r.add_argument("--wikidelta-python", help="python executable for wikidelta.py (default: current interpreter)")
    r.add_argument("--delta-dir", help="use this change set (changed.tsv.gz, deleted.tsv, summary.json) instead of fetching and parsing a day")
    r.add_argument("--vecs-dir", help="use these embeddings (nomic-* or shard-* npy files) instead of running --embed-cmd")
    r.add_argument("--wait-vecs", action="store_true", help="with --vecs-dir: wait for manifest.json there before the vector merge")
    r.add_argument("--embed-cmd", help="pluggable command creating nomic-*.{ids,vecs}.npy in {out_dir} from {texts}")
    r.add_argument("--merges-limit", type=int, default=31)
    r.add_argument("--repair-names", action="store_true",
                   help="one-time repair of the names rows (kinds 1 and 2) of every wiki article in this day's lookup.sqlite; "
                        "a file REPAIR-NAMES next to --state does the same and is consumed when the day has built")
    r.add_argument("--max-segments", type=int, default=6,
                   help="text/wiki: when the day's segment would pass this many, merge every segment into one first and ship the index whole (default 6, at most 8: "
                        "Tantivy merges on its own there, with bytes that cannot be reproduced)")
    r.add_argument("--tantivy-structure", help="the tantivy-structure binary for that merge (default: tools/tantivy-structure/tantivy-structure next to the code, "
                                               "$TANTIVY_STRUCTURE, the PATH)")
    r.add_argument("--data-checks", choices=("enforce", "warn"), default="enforce",
                   help="the data checks of a full release (data_checks.py) on the day's folder before it becomes the release: "
                        "enforce = a finding refuses the day (default), warn = recorded and logged")
    r.add_argument("--no-drift-check", action="store_true")
    r.add_argument("--no-recall-check", action="store_true")
    r.add_argument("--recall-queries", type=int, default=200)
    r.add_argument("--min-recall", type=float, default=0.90)
    r.add_argument("--store", help="optional ResultStore sqlite to compute Phase 4 affected keys (and --carry-answers)")
    r.add_argument("--equal", help="optional retrieval-equal names file from release_delta.py recheck")
    r.add_argument("--engine-api", help="optional new engine HTTP URL for release_delta.py recheck")
    r.add_argument("--answers-tokens-only", action="store_true",
                   help="vouch the stored answers by changed-row tokens alone (no retrieval recheck): the daily rule; a weekly hop passes --equal/--engine-api instead")
    r.add_argument("--carry-answers", action="store_true", help="carry the unaffected finished answers of --store to the new release")
    r.add_argument("--eng", help="new engine fingerprint required when --carry-answers is set")
    r.add_argument("--sign", help="optional Ed25519 PEM private key to sign manifests and update package")
    r.add_argument("--updates-manifest", help="optional latest.json path to update with the new release and update entry")
    r.add_argument("--no-selftest", action="store_true", help="skip update_pkg.py self-test apply check")
    r.add_argument("--parallel", type=int, default=int(os.environ.get("WIKI_DAILY_PARALLEL", "1") or 1),
                   help="how many of the independent stages (recall check, data checks, answers delta, package + self-test) run side by side; "
                        "1 = one after the other (default; env WIKI_DAILY_PARALLEL). A failure in one stops the others and is reported once")
    r.add_argument("--force-stage", action="append", default=[], metavar="NAME",
                   help="run this stage and every stage after it again even when its marker says it finished (repeatable; env WIKI_DAILY_FORCE=a,b)")
    r.add_argument("--names-index", help="a side index of the names rows by article (never shipped), so a day deletes the changed articles' names by key and not by a scan "
                                         "of the whole table ( 2.7); rebuilt by one scan whenever it does not describe the previous release's lookup.sqlite")
    r.add_argument("--noop-filter", action="store_true",
                   help="pages whose registry, card, names and alias rows the previous release already holds as the day would write them are not embedded and not written "
                        "(the text index still takes them); WIKI_NOOP_FILTER=1 is the same (phase 3 step 8; default off)")
    r.add_argument("--no-change-set", action="store_true", help="do not record the rows the writers touch: update_pkg.py and release_delta.py diff the two releases as before ( 2.2)")
    r.add_argument("--no-verify-rows", action="store_true", help="with the change set: do not also diff the two files and compare (the owner's switch, after 14 days of equal packages)")
    r.add_argument("--hash-cache", help="remembered file and content hashes, so the builds do not read an unchanged release again (default: hash-cache.json in --work, "
                                        "which the job keeps between days; 'off' = none)")
    r.add_argument("--dry-run", action="store_true", help="inspect/plan only; leave state, out-release, out-pkg, store untouched")
    a = ap.parse_args()
    if a.cmd == "stamp-sidecars":
        mp = json.load(open(os.path.join(a.rel_dir, "manifest.json"), encoding="utf-8"))
        done = stamp_carried_sidecars(a.rel_dir, mp["release"])
        write_release_manifest(a.rel_dir, mp, mp["release"], a.sign)
        print(json.dumps({"stamped": done, "release": mp["release"]}))
        return 0
    if a.cmd == "purge":
        mp = json.load(open(os.path.join(a.rel_dir, "manifest.json"), encoding="utf-8"))
        done = purge_tombstoned(a.rel_dir)
        related = purge_dangling_related(a.rel_dir)
        refs = purge_dangling_refs(a.rel_dir)
        if related:
            done = {**done, "related": related}
        if refs:
            done = {**done, "refs": refs}
        write_release_manifest(a.rel_dir, mp, mp["release"], a.sign)
        print(json.dumps({"purged": done, "release": mp["release"]}))
        return 0
    print(json.dumps(run_daily(a), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
