"""The builder store's side tables for part read sets and staleness (phase 3, stage A, step 4; design section 4.1).

Next to `parts` in the result store's SQLite file (builder only, never shipped). Side tables and not new columns, because the helper and
relay scripts insert into `parts` and `prov` by position.

    part_ids     one row per stored part that has a record: its id, class (exact | replay | global), whether the reads were recorded
                 (reads_v 1) or are only a placeholder for a part made before the recorder (reads_v 0), and the seq it was last
                 known equal at
    part_read_sets  one row per part: its point tokens and its scan tokens, each as a sorted blob of 8-byte integers, and the counts per table and
                 the SQL ids of its scans (stats). One row and about 8 bytes a token. The first version had a row per token in a table indexed by
                 token and by part: 1,217 rows an answer (about 32 bytes each with the two indexes, 630 inserts into a 12 GB file, each its own commit
                 and each under the store lock) in the real run of 2026-11-26. The sweep reads the blobs once (memoryview, set.isdisjoint: 26 million
                 tokens a second here, 16 s for 420 million) instead of probing an index per changed token.
    part_reads   the older layout (a row per token). Still read, when the file has it, so a record made before is never lost; never written.
    part_stale   parts the sweep found stale: get_part answers "not stored" for them until the part is written again
    answer_parts the inverse of an answer's `pk` stamp: which answer is made of which parts (answer key without the release)
    base_record  what the retrieval of a base part looked like, for the percolation checks (step 10; created here, written there)
    seqs         the releases the builder has followed, in order

install() puts the methods on result_store.ResultStore by rebinding, as readset.py and parts_ident.py do, because result_store.py is
imported by the stages' reach and an edit to it would give every stored base and local part a new version on install. It is called
from stage_parts.py under SEARCH_READSET=1. With the flag off nothing here is imported by the engine.

The module-level functions take a sqlite3 connection, so the sweep (its own process) uses the same code as the engine.
Standard library only."""
from __future__ import annotations

import array
import functools
import json
import os
import sqlite3
import sys
import time

import readset as _readset

DDL = (
    "CREATE TABLE IF NOT EXISTS part_ids (pid INTEGER PRIMARY KEY, stage TEXT NOT NULL, key TEXT NOT NULL, reads_v INTEGER NOT NULL, "
    "cls TEXT NOT NULL, basis_seq INTEGER NOT NULL, UNIQUE (stage, key))",
    "CREATE TABLE IF NOT EXISTS part_read_sets (pid INTEGER PRIMARY KEY, n_pts INTEGER NOT NULL, n_scs INTEGER NOT NULL, pts BLOB NOT NULL, scs BLOB NOT NULL, stats TEXT)",
    "CREATE TABLE IF NOT EXISTS part_stale (pid INTEGER PRIMARY KEY, stale_seq INTEGER NOT NULL, why TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS answer_parts (pid INTEGER NOT NULL, akey TEXT NOT NULL, PRIMARY KEY (pid, akey)) WITHOUT ROWID",
    "CREATE INDEX IF NOT EXISTS answer_parts_akey ON answer_parts (akey)",
    "CREATE TABLE IF NOT EXISTS base_record (pid INTEGER PRIMARY KEY, wiki_floor REAL, wiki_full INTEGER, sem_floor REAL, sem_full INTEGER, "
    "terms BLOB, margin REAL)",
    "CREATE TABLE IF NOT EXISTS seqs (seq INTEGER PRIMARY KEY, release TEXT UNIQUE NOT NULL, parent INTEGER, at REAL NOT NULL, "
    "manifest_sha TEXT NOT NULL, changes_sha TEXT)",
    # the migration (twin/loop_migrate.py): a base part copied from its release-scheme key to its content key; the rollback deletes exactly these
    "CREATE TABLE IF NOT EXISTS loop_rekeyed (stage TEXT NOT NULL, key TEXT NOT NULL, from_key TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY (stage, key)) WITHOUT ROWID",
)
STAGES = ("base", "card", "place", "verdict", "list", "local")          # the stages a `pk` stamp names (stage_parts.part_stamp)
CHUNK = 500
READS_V = _readset.READS_V                         # what reads_v holds for a part the current recorder wrote


def ensure(db) -> None:
    """Create the side tables that are missing (no write lock when all are there)."""
    have = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'index')")}
    for sql in DDL:
        if sql.split()[5] not in have:
            db.execute(sql)


def current_seq(db) -> int:
    r = db.execute("SELECT max(seq) FROM seqs").fetchone()
    return r[0] or 0


def begin_seq(db, release: str, manifest_sha: str, changes_sha: str | None = None) -> int:
    """The seq of `release` (made when it is new; the parent is the one before)."""
    r = db.execute("SELECT seq FROM seqs WHERE release = ?", (release,)).fetchone()
    if r:
        return r[0]
    parent = current_seq(db) or None
    cur = db.execute("INSERT INTO seqs (release, parent, at, manifest_sha, changes_sha) VALUES (?, ?, ?, ?, ?)",
                     (release, parent, time.time(), manifest_sha, changes_sha))
    return cur.lastrowid


def head_release(db):
    """The release of the newest seq (the one the last sweep marked parts for), or None when no sweep has ever run on this store."""
    r = db.execute("SELECT release FROM seqs ORDER BY seq DESC LIMIT 1").fetchone()
    return r[0] if r else None


def writer_allowed(db, release) -> bool:
    """May an engine that runs `release` write parts to this store? Stage A precondition (design 13.6), made a rule of the store: once a
    sweep has run, only an engine on the release the newest sweep marked parts for may write a part, a read set or take a stale mark off.
    An engine on any other release (an older one, or one the store has never heard of) would store a body computed from data the hop
    changed under a key that does not name its release, and take the stale mark off it. Before the first sweep nothing is marked and every
    writer is allowed."""
    head = head_release(db)
    return head is None or (bool(release) and release == head)


def pid_of(db, stage: str, key: str, create: bool = False):
    r = db.execute("SELECT pid FROM part_ids WHERE stage = ? AND key = ?", (stage, key)).fetchone()
    if r:
        return r[0]
    if not create:
        return None
    # a part stored before the recorder: a placeholder whose class says "replay it", never "carry it"
    cur = db.execute("INSERT INTO part_ids (stage, key, reads_v, cls, basis_seq) VALUES (?, ?, 0, 'replay', ?)", (stage, key, current_seq(db)))
    return cur.lastrowid


def pack(toks) -> bytes:
    """Sorted, distinct 63-bit tokens as little-endian 8-byte integers."""
    a = array.array("Q", sorted(set(toks)))
    if sys.byteorder == "big":
        a.byteswap()
    return a.tobytes()


def unpack(blob) -> list:
    if not blob:
        return []
    a = array.array("Q")
    a.frombytes(bytes(blob))
    if sys.byteorder == "big":
        a.byteswap()
    return list(a)


def _legacy(db) -> bool:
    """The file has the older one-row-per-token table."""
    return db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'part_reads'").fetchone() is not None


def put_reads(db, stage: str, key: str, reads) -> int:
    """Write the reads of a part that was just stored: its row, its tokens (one row, one write), and clear its stale mark. `reads` is a
    readset.Reads. One transaction: the store lock is held for a handful of page writes, not for a thousand."""
    own = not db.in_transaction
    if own:
        db.execute("BEGIN IMMEDIATE")
    try:
        seq = current_seq(db)
        pid = pid_of(db, stage, key, create=True)
        point, scans = reads.tokens()
        db.execute("UPDATE part_ids SET reads_v = ?, cls = ?, basis_seq = ? WHERE pid = ?", (READS_V, reads.klass(stage), seq, pid))
        db.execute("INSERT OR REPLACE INTO part_read_sets (pid, n_pts, n_scs, pts, scs, stats) VALUES (?, ?, ?, ?, ?, ?)",
                   (pid, len(point), len(scans), pack(point), pack(scans), json.dumps(reads.stats(), separators=(",", ":"), sort_keys=True)))
        if _legacy(db):
            db.execute("DELETE FROM part_reads WHERE pid = ?", (pid,))
        db.execute("DELETE FROM part_stale WHERE pid = ?", (pid,))
        if own:
            db.execute("COMMIT")
    except BaseException:
        if own and db.in_transaction:
            db.execute("ROLLBACK")
        raise
    return pid


def forget_reads(db, stage: str, key: str) -> None:
    """A part was written with no record of its reads: its old tokens do not describe it. It becomes a placeholder (replay class) and is no
    longer stale (the body is new)."""
    pid = pid_of(db, stage, key)
    if pid is None:
        return
    db.execute("UPDATE part_ids SET reads_v = 0, cls = 'replay', basis_seq = ? WHERE pid = ?", (current_seq(db), pid))
    db.execute("DELETE FROM part_read_sets WHERE pid = ?", (pid,))
    if _legacy(db):
        db.execute("DELETE FROM part_reads WHERE pid = ?", (pid,))
    db.execute("DELETE FROM part_stale WHERE pid = ?", (pid,))


def is_stale(db, stage: str, key: str) -> bool:
    return db.execute("SELECT 1 FROM part_ids p JOIN part_stale s ON s.pid = p.pid WHERE p.stage = ? AND p.key = ?", (stage, key)).fetchone() is not None


def mark_stale(db, pids, seq: int, why: str) -> int:
    pids = list(pids)
    db.executemany("INSERT OR REPLACE INTO part_stale (pid, stale_seq, why) VALUES (?, ?, ?)", [(p, seq, why) for p in pids])
    return len(pids)


def unmark(db, pids) -> int:
    pids = list(pids)
    db.executemany("DELETE FROM part_stale WHERE pid = ?", [(p,) for p in pids])
    return len(pids)


def hits_by_tokens(db, points, scans=(), cls: str | None = None) -> tuple:
    """({pid: stage} of the parts that read any of `points` as a point read, {pid: stage} of those that scanned any of `scans`): one pass over
    the stored sets, whatever the number of tokens. Sets written by the older layout (part_reads) are probed by index."""
    points, scans = set(points), set(scans)
    by_point: dict = {}
    by_scan: dict = {}
    sql = "SELECT s.pid, p.stage, s.pts, s.scs FROM part_read_sets s JOIN part_ids p ON p.pid = s.pid" + (" WHERE p.cls = ?" if cls else "")
    for pid, stage, pts, scs in db.execute(sql, (cls,) if cls else ()):
        if points and pts and not points.isdisjoint(_view(pts)):
            by_point[pid] = stage
        if scans and scs and not scans.isdisjoint(_view(scs)):
            by_scan[pid] = stage
    if _legacy(db):
        for out, toks, kind in ((by_point, points, 0), (by_scan, scans, 1)):
            toks = list(toks)
            for i in range(0, len(toks), CHUNK):
                part = toks[i:i + CHUNK]
                q = ",".join("?" * len(part))
                sql = f"SELECT DISTINCT p.pid, p.stage FROM part_reads r JOIN part_ids p ON p.pid = r.pid WHERE r.kind = ? AND r.tok IN ({q})"
                args = [kind] + part
                if cls:
                    sql += " AND p.cls = ?"
                    args.append(cls)
                out.update(db.execute(sql, args).fetchall())
    return by_point, by_scan


def _view(blob):
    if sys.byteorder == "little":
        return memoryview(blob).cast("Q")
    return unpack(blob)


def pids_by_tokens(db, toks, kind: int = 0, cls: str | None = None) -> dict:
    """{pid: stage} of the parts that read any of these tokens as a point read (kind 0) or as a scan (kind 1); optionally only one class."""
    got = hits_by_tokens(db, toks if kind == 0 else (), toks if kind == 1 else (), cls)
    return got[kind]


def link_answer(db, akey: str, pk) -> int:
    """Record which parts the answer `akey` (its key without the release) is made of, from its `pk` stamp. Returns the number of parts."""
    if not isinstance(pk, dict):
        return 0
    n = 0
    db.execute("DELETE FROM answer_parts WHERE akey = ?", (akey,))
    for stage in STAGES:
        for key in pk.get(stage) or ():
            if isinstance(key, str):
                db.execute("INSERT OR IGNORE INTO answer_parts (pid, akey) VALUES (?, ?)", (pid_of(db, stage, key, create=True), akey))
                n += 1
    return n


def answers_of(db, pids) -> set:
    out: set = set()
    pids = list(pids)
    for i in range(0, len(pids), CHUNK):
        part = pids[i:i + CHUNK]
        out.update(r[0] for r in db.execute(f"SELECT DISTINCT akey FROM answer_parts WHERE pid IN ({','.join('?' * len(part))})", part))
    return out


def reads_of(db, stage: str, key: str):
    """(point tokens, scan tokens) of a part, or None for a part with no record (a placeholder or an unknown part)."""
    pid = pid_of(db, stage, key)
    if pid is None:
        return None
    return tokens_of(db, pid)


def tokens_of(db, pid: int):
    """(point tokens, scan tokens) of the part `pid`, or None when it has no record."""
    row = db.execute("SELECT reads_v FROM part_ids WHERE pid = ?", (pid,)).fetchone()
    if not row or not row[0]:
        return None
    got = db.execute("SELECT pts, scs FROM part_read_sets WHERE pid = ?", (pid,)).fetchone()
    if got:
        return unpack(got[0]), unpack(got[1])
    if _legacy(db):
        rows = db.execute("SELECT tok, kind FROM part_reads WHERE pid = ?", (pid,)).fetchall()
        return [t for t, k in rows if k == 0], [t for t, k in rows if k == 1]
    return None


def read_stats(db) -> dict:
    """What the stored read sets cost and where the scans are, for the sweep's report: per stage the parts, the tokens (mean and total), the
    bytes of the blobs, the point tokens per table, and, per scanned table, the parts and the SQL ids that scanned it."""
    out: dict = {}
    for stage, n, pts, scs, nbytes in db.execute("SELECT p.stage, count(*), sum(s.n_pts), sum(s.n_scs), sum(length(s.pts) + length(s.scs)) "
                                                   "FROM part_read_sets s JOIN part_ids p ON p.pid = s.pid GROUP BY p.stage"):
        out[stage] = {"parts": n, "point_tokens": pts or 0, "scan_tokens": scs or 0, "blob_bytes": nbytes or 0, "tokens_per_part": round((pts or 0) / n, 1),
                      "tabs": {}, "scans": {}}
    for stage, st in db.execute("SELECT p.stage, s.stats FROM part_read_sets s JOIN part_ids p ON p.pid = s.pid WHERE s.stats IS NOT NULL"):
        try:
            d = json.loads(st)
        except ValueError:
            continue
        o = out.setdefault(stage, {"parts": 0, "tabs": {}, "scans": {}})
        for t, c in d.get("tabs", {}).items():
            o["tabs"][t] = o["tabs"].get(t, 0) + c
        for t, hs in d.get("scans", {}).items():
            e = o["scans"].setdefault(t, {"parts": 0, "sql_ids": {}})
            e["parts"] += 1
            for h in hs or ["(outside a handler)"]:
                e["sql_ids"][h] = e["sql_ids"].get(h, 0) + 1
    return out


def rekey(db, stage: str, old_key: str, new_key: str) -> str:
    """The migration's one write: the stored body of (stage, old_key) is also stored under new_key, with a placeholder part_ids row (reads_v 0,
    replay class: nothing was recorded for it, so the sweep will not vouch for it by its reads) and a loop_rekeyed row so a rollback finds it.
    Never replaces: a body already under new_key stays. -> "rekeyed" | "exists" | "missing" | "same"."""
    if old_key == new_key:
        return "same"
    if db.execute("SELECT 1 FROM parts WHERE stage = ? AND key = ?", (stage, new_key)).fetchone():
        return "exists"
    own = not db.in_transaction
    if own:
        db.execute("BEGIN IMMEDIATE")
    try:
        n = db.execute("INSERT OR IGNORE INTO parts (stage, key, h, body, at) SELECT stage, ?, h, body, at FROM parts WHERE stage = ? AND key = ?",
                       (new_key, stage, old_key)).rowcount
        if n:
            pid_of(db, stage, new_key, create=True)
            db.execute("INSERT OR IGNORE INTO loop_rekeyed (stage, key, from_key, at) VALUES (?, ?, ?, ?)", (stage, new_key, old_key, time.time()))
        if own:
            db.execute("COMMIT")
    except BaseException:
        if own and db.in_transaction:
            db.execute("ROLLBACK")
        raise
    return "rekeyed" if n else "missing"


# ------------------------------------------------------------------------------------------------ the engine's store
def install() -> None:
    """Put the side tables' methods on result_store.ResultStore, once. get_part answers 'not stored' for a stale part; put_part and
    put_finished keep the side tables in step; ResultStore.honors_stale is True, which parts_ident.ContentParts requires."""
    import result_store as rs
    R = rs.ResultStore
    if getattr(R, "honors_stale", False):
        return

    def tables(self):
        if not getattr(self, "_rs_tables", False):
            with self.lock:
                ensure(self.db)
            self._rs_tables = True

    orig_get, orig_put, orig_fin = R.get_part, R.put_part, R.put_finished
    R.refused_writes = 0

    def allowed(self):
        """False for a write from an engine that is not on the head release (counted in R.refused_writes). Called with the lock free.
        The engine's release is read here, not at install: it does not change in a running engine, and a test can move it."""
        with self.lock:
            ok = writer_allowed(self.db, (os.environ.get("SEARCH_RELEASE_ID") or "").strip())
            head = head_release(self.db)
        if not ok:
            self.refused_writes = getattr(self, "refused_writes", 0) + 1
            if self.refused_writes == 1:
                print(f"part_reads: a write from this engine (release {(os.environ.get('SEARCH_RELEASE_ID') or '')!r}) was REFUSED: the store's newest sweep is for "
                      f"{head!r}; further refusals are only counted (store.refused_writes)", file=sys.stderr, flush=True)
        return ok

    @functools.wraps(orig_get)
    def get_part(self, stage, key):
        tables(self)
        with self.lock:
            stale = is_stale(self.db, stage, key)
        return None if stale else orig_get(self, stage, key)

    @functools.wraps(orig_put)
    def put_part(self, stage, key, h, raw):
        tables(self)
        if not allowed(self):
            return
        orig_put(self, stage, key, h, raw)
        with self.lock:
            forget_reads(self.db, stage, key)

    @functools.wraps(orig_fin)
    def put_finished(self, release, key, value):
        ok = orig_fin(self, release, key, value)
        if ok and isinstance(value, dict) and value.get("pk"):
            tables(self)
            if not allowed(self):                  # the links are by answer key without the release: an old engine's would replace the head's
                return ok
            with self.lock:
                link_answer(self.db, key, value["pk"])
        return ok

    def put_part_reads(self, stage, key, reads):
        tables(self)
        if not allowed(self):
            return None
        with self.lock:
            return put_reads(self.db, stage, key, reads)

    def rekey_part(self, stage, old_key, new_key):
        tables(self)
        if not allowed(self):
            return "refused"
        with self.lock:
            return rekey(self.db, stage, old_key, new_key)

    def reads_of_part(self, stage, key):
        tables(self)
        with self.lock:
            return reads_of(self.db, stage, key)

    def get_part_stored(self, stage, key):
        """The stored body of a part whether or not the sweep marked it stale (the replay reads what it had before it computes again)."""
        return orig_get(self, stage, key)

    R.get_part, R.put_part, R.put_finished = get_part, put_part, put_finished
    R.get_part_stored = get_part_stored
    R.put_part_reads, R.reads_of_part, R.rekey_part = put_part_reads, reads_of_part, rekey_part
    R.honors_stale = True
