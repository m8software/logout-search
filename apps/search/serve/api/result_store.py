"""Precomputed results on disk (2026-11-04, owner: "can't we just pre-compute and save to the DB").

The warmer's searches are kept in a SQLite file, so they survive a restart and do not crowd the in-memory cache.
Only the ranked list (and the "has branches" check) is kept: it depends on the release, the engine's code and its
settings, all frozen until a deploy, while news, scores, weather and answers stay live on every search.

Every row carries the engine's FINGERPRINT: the release manifest, the engine's code and models, and every SEARCH_*
setting that changes results. A row with another fingerprint is never served, so a deploy can never serve the old
code's results as its own; the warmer then rebuilds the head first.

Between deploys (2026-11-14, owner: "fix deploy store issue"): every deploy retired every row, so until the warmer
and the home twin had rebuilt them every visitor's search was computed afresh (public then held 3-4 new searches a
second against 40 stored ones). A visitor's search with no row of this fingerprint is now served the PREVIOUS
fingerprint's row (the newest other fingerprint in the file, chosen when the store opens, under the same snapshot
key, younger than max_age). The warmer never reads them: it computes and writes under the new fingerprint, which
replaces the old row for visitors. A deploy that must not show the old results (a results bug fixed) sets
SEARCH_STORE_PREV=0 (search_api).

Privacy: only the warmer's requests write (search_api: warm=1). A visitor's search is never written here.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import zlib

# Settings that change how fast or where, never which results: left out of the fingerprint.
NOT_RESULTS = frozenset((
    "SEARCH_START_TRACE", "SEARCH_TEST_NO_READAHEAD", "SEARCH_WARM_POSTINGS", "SEARCH_WARM_MAX_S", "SEARCH_START_WARM", "SEARCH_WARM_READ_S", "SEARCH_TYPING_WAIT_S", "SEARCH_PREPARE_ONLY", "SEARCH_SELFCHECK_STAGE_MS",
    "SEARCH_BG_QUIET_S", "SEARCH_COLD_BUDGET_S", "SEARCH_WARMUP_MAX_S", "SEARCH_WARMUP_MAX_BYTES", "SEARCH_STORE_OPEN_WAIT_S",
    "SEARCH_CACHE_TTL_S", "SEARCH_COMPUTE_CACHE", "SEARCH_PARTS", "SEARCH_FINISHED", "SEARCH_FINISHED_MAX_AGE_S", "SEARCH_CACHE_STATIC_TTL_S", "SEARCH_CACHE_MAX", "SEARCH_ORT_PREPACK", "SEARCH_ORT_SPIN",
    "SEARCH_CE_THREADS", "SEARCH_API_ALLOW_FROM", "SEARCH_MEMSTAT", "SEARCH_SQLITE_CACHE_KB", "SEARCH_IVF_KERN",
    "SEARCH_IVF_KERN_LIB", "SEARCH_STORE", "SEARCH_STORE_MAX_AGE_S", "SEARCH_STORE_REFRESH_S", "SEARCH_BIND",
    "SEARCH_PORT", "SEARCH_LOG", "SEARCH_REQUIRE_KINDS_MODEL", "SEARCH_NEWS_FILL_EVERY_S", "SEARCH_NEWS_VEC_MAX",
    "SEARCH_STORE_INBOX_EVERY_S", "SEARCH_STORE_PREV", "SEARCH_RADAR_DIR", "SEARCH_SHOP_NAMES", "SEARCH_SHOP_MIN", "SEARCH_SHOP_BOX", "SEARCH_SITENAV", "SEARCH_CURATED", "SEARCH_CURATED_FILL", "SEARCH_CARDLINKS",      # the card's site tree: drawn per request, never stored
    "SEARCH_BREADTH", "SEARCH_BREADTH_FLOOR",                                                   # breadth_list shapes /instant after the store
    "SEARCH_WIKILINKS", "SEARCH_BREADTH_WIKI", "SEARCH_BREADTH_CITE", "SEARCH_BREADTH_WIKI_MIN", "SEARCH_BREADTH_WIKI_FROM",
    "SEARCH_SE_INDEX", "SEARCH_SE_ROWS", "SEARCH_SE_MIN", "SEARCH_SE_POOL", "SEARCH_SE_REUSE",                                           # the Stack Exchange how-to rows: after the store too  # W / C letters: same place, after the store
))
STAMP_KEYS = frozenset(("eng", "pk", "dev", "ct"))      # what built a finished answer, not what it says
CODE_SUFFIXES = (".py", ".json", ".so")
# Files in the engine folder that never change a search's results (the warmer, the WebRTC peer and its stand-ins,
# dev tooling, this store; the stores table, read only by the buy section, which is drawn after the store and never
# stored): a change to them must not retire every stored row.
NOT_RESULT_CODE = frozenset(("warm.py", "rtc_peer.py", "rtc_selfcheck.py", "av.py", "av_absent.py", "memstat.py",
                             "sq_candidates.py", "native_host.py", "result_store.py", "compute_cache.py", "parts.py",
                             "stage_version.py", "shop_stores.json"))


def _hash_tree(h, root: str, suffixes=None, sizes_only: bool = False) -> None:
    """Every file under root (sorted): its path and either its bytes or, for big model files, its size and mtime."""
    if not root or not os.path.exists(root):
        h.update(f"missing:{root}".encode())
        return
    if os.path.isfile(root):
        paths = [root]
    else:
        paths = []
        for d, _ds, fs in os.walk(root):
            paths += [os.path.join(d, f) for f in fs if not f.endswith(".pyc") and "__pycache__" not in d]
    for p in sorted(paths):
        if suffixes and (not p.endswith(suffixes) or os.path.basename(p) in NOT_RESULT_CODE):
            continue
        h.update(p.encode())
        st = os.stat(p)
        if sizes_only:
            h.update(f"{st.st_size}:{int(st.st_mtime)}".encode())
        else:
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)


def _in_manifest(model_dir: str, release_dir: str | None) -> bool:
    """True when every file of model_dir is a file of the release, listed in its manifest with that size: the
    manifest's sha256 (hashed whole into the fingerprint) then stands for its bytes. Install times differ between
    machines holding the same release, so size + mtime would split one engine's rows in two (2026-11-04: the same
    rc13 installed 50 s apart on indexhost and public)."""
    if not release_dir:
        return False
    rel = os.path.realpath(release_dir)
    root = os.path.realpath(model_dir)
    if not root.startswith(rel + os.sep):
        return False
    try:
        with open(os.path.join(rel, "manifest.json")) as f:
            listed = {e["path"]: e.get("bytes") for e in json.load(f).get("files", []) if isinstance(e, dict)}
    except (OSError, ValueError, KeyError, TypeError):
        return False
    found = 0
    for d, _ds, fs in os.walk(root):
        for name in fs:
            p = os.path.join(d, name)
            if listed.get(os.path.relpath(p, rel)) != os.stat(p).st_size:
                return False
            found += 1
    return found > 0


PARTS_AT_INDEX = "CREATE INDEX IF NOT EXISTS parts_at ON parts (at)"


def fingerprint(app_dir: str, release_dir: str | None, model_dirs=(), env=None) -> str:
    """The engine's results fingerprint: code, release manifest, models, result settings. 16 hex digits.
    The same image, release and settings give the same fingerprint on any machine, so rows computed elsewhere can
    be served here (ship.sh, 2026-11-04)."""
    env = os.environ if env is None else env
    h = hashlib.sha256(b"logout-result-store/2")
    _hash_tree(h, app_dir, CODE_SUFFIXES)
    if release_dir:
        _hash_tree(h, os.path.join(release_dir, "manifest.json"))
    for m in model_dirs:
        if _in_manifest(m, release_dir):
            h.update(f"manifest:{os.path.relpath(os.path.realpath(m), os.path.realpath(release_dir))}".encode())
        else:
            _hash_tree(h, m, sizes_only=True)
    for k in sorted(env):
        if k.startswith("SEARCH_") and k not in NOT_RESULTS:
            h.update(f"{k}={env[k]}".encode())
    return h.hexdigest()[:16]


def key_hash(key: str) -> int:
    """48-bit hash of a store key (the verify file of lists_build.py names rows by it; the same function is repeated there)."""
    return int.from_bytes(hashlib.sha256(key.encode()).digest()[:6], "big")


def _batches(cur, n: int = 1000):
    while True:
        rows = cur.fetchmany(n)
        if not rows:
            return
        yield rows


def norm_key(parts) -> str:
    """A stable text key for a cache tuple (frozensets sorted)."""
    def conv(x):
        if isinstance(x, (frozenset, set)):
            return sorted(conv(v) for v in x)
        if isinstance(x, (tuple, list)):
            return [conv(v) for v in x]
        return x
    return json.dumps(conv(parts), separators=(",", ":"), ensure_ascii=False, default=str)


WAL_LIMIT_BYTES = 64 << 20                 # the write-ahead log is kept at or under this after a checkpoint (journal_size_limit)
skip_box = contextvars.ContextVar("store_skip", default=None)     # the engine sets [False] per visitor request: set to [True] by the first read that timed out on the lock


class ResultStore:
    """rows(fp, kind, key, body, at). Thread-safe: one connection behind a lock (reads are well under a millisecond)."""

    def __init__(self, path: str, fp: str, max_age_s: float = 86400.0):
        self.path, self.fp, self.max_age = path, fp, max_age_s
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=5)
        # An already initialised store is opened with reads only: the journal mode is changed only when it is not WAL, and a table
        # is created only when it is missing. Every statement that writes needs the write lock and the WAL index, and a start that
        # asked for them while another process had the file (curated-dashboard.py reads it every few minutes; on a side-by-side
        # deploy the old engine) failed with "locking protocol" (staging, 2026-11-16) and the engine ran without its store.
        if str(self.db.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute(f"PRAGMA journal_size_limit={WAL_LIMIT_BYTES}")      # a checkpoint that empties the WAL cuts the file back to this (it kept a take-in's high-water mark: 4.8 GB beside 3.2 GB of rows on buildbox)
        self._tables = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        self._ddl("CREATE TABLE IF NOT EXISTS rows (fp TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL, "
                        "body BLOB NOT NULL, at REAL NOT NULL, PRIMARY KEY (fp, kind, key)) WITHOUT ROWID")
        # Curated answers (2026-11-05): a list chosen offline by a large model for a name, keyed by RELEASE, not by
        # this engine's fingerprint (a code change must not retire them; tools/curated-build.py writes them).
        self._ddl("CREATE TABLE IF NOT EXISTS curated (release TEXT NOT NULL, key TEXT NOT NULL, body BLOB NOT NULL, "
                        "at REAL NOT NULL, PRIMARY KEY (release, key)) WITHOUT ROWID")
        # Finished answers (2026-11-12): the visitor-independent part of a whole answer (list, card, place, kinds...)
        # built ahead of time by a copy of this engine, keyed by RELEASE like the curated lists: a code change does
        # not empty it, entries are replaced as the builder gets to them.
        self._ddl("CREATE TABLE IF NOT EXISTS finished (release TEXT NOT NULL, key TEXT NOT NULL, body BLOB NOT NULL, "
                        "at REAL NOT NULL, PRIMARY KEY (release, key)) WITHOUT ROWID")
        # When the builder's current engine last CONFIRMED a finished answer that came out unchanged (2026-11-15, audit DB-03): `at`
        # stays the "content last changed" time the lists publish uses to decide what to ship; serving gates on
        # max(at, checked), so a stable answer the nightly rebuild re-verifies does not age out 21 days after it was first made.
        # A table of its own, not a column: other scripts insert into `finished` by position.
        self._ddl("CREATE TABLE IF NOT EXISTS finished_checked (release TEXT NOT NULL, key TEXT NOT NULL, checked REAL NOT NULL, "
                        "PRIMARY KEY (release, key)) WITHOUT ROWID")
        # What a finished answer's retrieval returned (2026-11-15 phase 4): an ordered (url, score) hash and the
        # candidate url tokens, builder side only (never shipped, never read when serving). release_delta.py reads it.
        self._ddl("CREATE TABLE IF NOT EXISTS prov (release TEXT NOT NULL, key TEXT NOT NULL, cand_hash TEXT NOT NULL, "
                        "cand BLOB NOT NULL, calls TEXT, PRIMARY KEY (release, key)) WITHOUT ROWID")
        if "calls" not in {c[1] for c in self.db.execute("PRAGMA table_info(prov)")}:
            self.db.execute("ALTER TABLE prov ADD COLUMN calls TEXT")
        # Shopping departments (2026-11-13): for a name from a store's search suggestions, how sure a
        # local model is that it is shopped for (p) and where (d, with its confidence c). Labelled at home, shipped
        # like the lists; keyed by the name alone: it does not depend on the release or on this engine's code.
        self._ddl("CREATE TABLE IF NOT EXISTS dept (key TEXT PRIMARY KEY, p REAL NOT NULL, d TEXT NOT NULL, c REAL NOT NULL, "
                        "at REAL NOT NULL) WITHOUT ROWID")
        # Parts of an answer (phase 2, 2026-11-15, parts.py): one stage's output under an exact key (stage code
        # version, settings, data, inputs); h = the body's own hash, for the stages after it. Never retired by a
        # deploy: a part whose stage did not change is found again under the same key.
        new_parts = "parts" not in self._tables
        self._ddl("CREATE TABLE IF NOT EXISTS parts (stage TEXT NOT NULL, key TEXT NOT NULL, h TEXT NOT NULL, "
                        "body BLOB NOT NULL, at REAL NOT NULL, PRIMARY KEY (stage, key)) WITHOUT ROWID")
        # prune() finds old parts through this index. Without it the clean-up reads every part's body to reach `at`, the column after
        # it: 10 minutes at every start of the builder on a 35 GB store (2026-12-07). Made here only with a NEW table: on a store that
        # already holds parts, building it is that same long read, so it is made by hand under a hold (docs/operations/search-upkeep.md).
        if new_parts:
            self.db.execute(PARTS_AT_INDEX)
        self._parts_at = bool(self.db.execute("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'parts_at'").fetchone())
        # When a part was last READ (audit DB-09/B-09): in a table of its own, because the helper and relay scripts insert into `parts`
        # by position. prune() drops parts nobody has read for weeks; a part not in here counts from its write time.
        self._ddl("CREATE TABLE IF NOT EXISTS parts_used (stage TEXT NOT NULL, key TEXT NOT NULL, used REAL NOT NULL, "
                        "PRIMARY KEY (stage, key)) WITHOUT ROWID")
        # The card set (cards once; card_text.py): a card's lead and picture, once per subject (the card's page) and field,
        # keyed by RELEASE. ver = the card_text version that made it; body = zlib(JSON value), a JSON null = "no picture".
        self._ddl("CREATE TABLE IF NOT EXISTS cards (release TEXT NOT NULL, subject TEXT NOT NULL, field TEXT NOT NULL, "
                        "title TEXT NOT NULL, ver TEXT NOT NULL, body BLOB NOT NULL, at REAL NOT NULL, "
                        "PRIMARY KEY (release, subject, field)) WITHOUT ROWID")
        # The buy section's table of stores and departments: shipped as data like the lists, not carried in the engine's code.
        # One row (k = "table"), JSON text; the newest `at` wins. The file bundled beside the engine is the fallback until one is here.
        self._ddl("CREATE TABLE IF NOT EXISTS shop_table (k TEXT PRIMARY KEY, at REAL NOT NULL, body TEXT NOT NULL) WITHOUT ROWID")
        self._touched: set = set()
        self.stats = {"hit": 0, "miss": 0, "put": 0, "skip": 0, "curated_hit": 0, "finished_hit": 0, "prev_hit": 0}
        self.opened = time.time()
        # the fingerprint before this one: the other fingerprint with the newest row (none on a first start)
        r = self.db.execute("SELECT fp FROM rows WHERE fp <> ? GROUP BY fp ORDER BY max(at) DESC LIMIT 1", (fp,)).fetchone()
        self.prev_fp = r[0] if r else None

    def _ddl(self, sql: str) -> None:
        """CREATE TABLE IF NOT EXISTS, skipped (no write lock) when the table is already there."""
        m = re.match(r"CREATE TABLE IF NOT EXISTS (\w+)", sql)
        if m and m.group(1) in self._tables:
            return
        self.db.execute(sql)

    yield_hook = None             # set by the engine: called between the chunks of an intake (waits for the searches in flight)
    trace_hook = None             # set by the engine under SEARCH_START_TRACE=1: (name, ms) of every wait for the lock
    READ_WAIT_S = 0.5             # a visitor's search that cannot get the store this soon computes without it (the intake no longer holds the lock; this is the bound)
    is_builder = staticmethod(lambda: False)   # set by the engine: True for a warm=1 request (the warmer, the builders): those always wait, an answer built without the store would be a wrong stored answer

    @contextlib.contextmanager
    def _rd(self):  # noqa: C901
        """The store for a read: yields True with the lock held, or False when the lock stayed taken for READ_WAIT_S (the reader treats
        that as "no stored row" and computes). The intake of a lists base used to hold this lock for the whole replace."""
        t0 = time.monotonic() if self.trace_hook is not None else 0.0
        box = skip_box.get()
        if box is not None and box[0] and not self.is_builder():
            got = False                           # this request already waited once for the lock: its other reads do not wait again (4 reads x 500 ms = a 2 s search, buildbox 2026-11-18)
        else:
            got = self.lock.acquire() if self.is_builder() else self.lock.acquire(timeout=self.READ_WAIT_S)
            if not got and box is not None:
                box[0] = True
        if self.trace_hook is not None:
            self.trace_hook("store lock (read)", (time.monotonic() - t0) * 1000)
        if not got:
            self.stats["busy"] = self.stats.get("busy", 0) + 1
        try:
            yield got
        finally:
            if got:
                self.lock.release()

    def get(self, kind: str, key: str, max_age: float | None = None):
        """(value, age_s) of a row of this fingerprint younger than max_age, else None."""
        with self._rd() as ok:
            r = self.db.execute("SELECT body, at FROM rows WHERE fp = ? AND kind = ? AND key = ?", (self.fp, kind, key)).fetchone() if ok else None
        age = time.time() - r[1] if r else None
        if not r or age > (self.max_age if max_age is None else max_age):
            self.stats["miss"] += 1
            return None
        self.stats["hit"] += 1
        return json.loads(zlib.decompress(r[0])), age

    def get_prev(self, kind: str, key: str):
        """(value, age_s) of the previous fingerprint's row younger than max_age, else None: for a visitor while the
        warmer has not rebuilt this row yet. A row of this fingerprint, once written, is always read first."""
        if not self.prev_fp:
            return None
        with self._rd() as ok:
            r = self.db.execute("SELECT body, at FROM rows WHERE fp = ? AND kind = ? AND key = ?", (self.prev_fp, kind, key)).fetchone() if ok else None
        if not r or time.time() - r[1] > self.max_age:
            return None
        self.stats["prev_hit"] += 1
        return json.loads(zlib.decompress(r[0])), time.time() - r[1]

    def put(self, kind: str, key: str, value) -> bool:
        """Keep value; refused (False) when it does not come back from JSON exactly as it went in."""
        text = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
        if json.loads(text) != value:
            self.stats["skip"] += 1
            return False
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO rows VALUES (?, ?, ?, ?, ?)",
                            (self.fp, kind, key, zlib.compress(text.encode(), 6), time.time()))
        self.stats["put"] += 1
        return True

    def import_file(self, path: str, kinds=("search", "names_places")) -> dict:
        """Rows computed by another engine (ship.sh): only this fingerprint's, only known kinds, only bodies that
        decode, younger than max_age; a row replaces ours only when it is newer. Returns counts."""
        n = {"added": 0, "newer": 0, "kept": 0, "refused": 0}
        now = time.time()
        src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            has = src.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'rows'").fetchone()
            if not has:                                    # a curated-only file
                return n
            for chunk in _batches(src.execute("SELECT fp, kind, key, body, at FROM rows"), self.INTAKE_CHUNK):   # never the whole file in memory
                self._import_rows(chunk, kinds, now, n)
                self._pause(self.INTAKE_YIELD_S)
        finally:
            src.close()
        return n

    def _import_rows(self, rows, kinds, now: float, n: dict) -> None:
        for fp, kind, key, body, at in rows:
            try:
                ok = (fp == self.fp and kind in kinds and isinstance(key, str) and len(key) < 4096
                      and isinstance(body, bytes) and len(body) < (2 << 20) and isinstance(at, float | int)
                      and now - self.max_age < at <= now + 60)
                if ok:
                    json.loads(zlib.decompress(body))
            except (zlib.error, ValueError):
                ok = False
            if not ok:
                n["refused"] += 1
                continue
            with self.lock:
                old = self.db.execute("SELECT at FROM rows WHERE fp = ? AND kind = ? AND key = ?", (fp, kind, key)).fetchone()
                if old and old[0] >= at:
                    n["kept"] += 1
                    continue
                self.db.execute("INSERT OR REPLACE INTO rows VALUES (?, ?, ?, ?, ?)", (fp, kind, key, body, float(at)))
            n["newer" if old else "added"] += 1

    def get_curated(self, release: str, key: str):
        """The curated body for (release, key), or None."""
        with self._rd() as ok:
            r = self.db.execute("SELECT body FROM curated WHERE release = ? AND key = ?", (release, key)).fetchone() if ok else None
        if not r:
            return None
        self.stats["curated_hit"] += 1
        return json.loads(zlib.decompress(r[0]))

    def curated_at(self, release: str, key: str):
        """When the curated entry for (release, key) was written, or None when there is none."""
        with self._rd() as ok:
            r = self.db.execute("SELECT at FROM curated WHERE release = ? AND key = ?", (release, key)).fetchone() if ok else None
        return r[0] if r else None

    def get_card(self, release: str, subject: str, field: str):
        """(value, version, at, title) of a subject's card field, or None (not held, or the store is busy: the stored card stands)."""
        with self._rd() as ok:
            r = self.db.execute("SELECT body, ver, at, title FROM cards WHERE release = ? AND subject = ? AND field = ?",
                                (release, subject, field)).fetchone() if ok else None
        if not r:
            return None
        try:
            return json.loads(zlib.decompress(r[0])), r[1], r[2], r[3]
        except (zlib.error, ValueError):
            return None

    def put_card(self, release: str, subject: str, field: str, title: str, ver: str, value) -> str:
        """Keep a subject's card field (the builder). The same value by the same version is left alone ("same": its time stays, so
        it is not shipped again); the same value by another version only moves the version ("stamped"); else "written"."""
        raw = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()
        with self.lock:
            r = self.db.execute("SELECT body, ver, title FROM cards WHERE release = ? AND subject = ? AND field = ?",
                                (release, subject, field)).fetchone()
            if r:
                try:
                    same = zlib.decompress(r[0]) == raw and r[2] == title
                except zlib.error:
                    same = False
                if same and r[1] == ver:
                    return "same"
                if same:
                    self.db.execute("UPDATE cards SET ver = ? WHERE release = ? AND subject = ? AND field = ?", (ver, release, subject, field))
                    return "stamped"
            self.db.execute("INSERT OR REPLACE INTO cards VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (release, subject, field, title, ver, zlib.compress(raw, 6), time.time()))
        return "written"

    CARD_FIELDS = ("lead", "lead_full", "image")

    def _ok_card(self, rel, subject, field, title, ver, body, at, release, now) -> bool:
        try:
            ok = (rel == release and isinstance(subject, str) and 0 < len(subject) < 2048 and field in self.CARD_FIELDS
                  and isinstance(title, str) and isinstance(ver, str) and isinstance(body, bytes) and len(body) < (1 << 20)
                  and isinstance(at, float | int) and at <= now + 60)
            if ok:
                v = json.loads(zlib.decompress(body))
                ok = (isinstance(v, str) if field == "lead" else v is None or isinstance(v, str) if field == "lead_full"
                      else v is None or (isinstance(v, dict) and isinstance(v.get("src"), str)))
            return ok
        except (zlib.error, ValueError):
            return False

    def import_cards(self, path: str, release: str, chunk: int = 200, yield_s: float = 0.002) -> dict:
        """Card-set rows of this release from a file (twin/ship-answers.sh, a lists base or delta); newer replaces ours. Bounded:
        `chunk` rows are read, checked and written at a time on a connection of its own (the store lock is never taken, so no
        search waits behind it), with a pause for the searches in flight between chunks."""
        n = {"added": 0, "newer": 0, "kept": 0, "refused": 0}
        now = time.time()
        src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            if not src.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'cards'").fetchone():
                return n
            cols = [c[1] for c in src.execute("PRAGMA table_info(cards)")]
            if cols[:7] != ["release", "subject", "field", "title", "ver", "body", "at"]:
                return n
            cur = src.execute("SELECT release, subject, field, title, ver, body, at FROM cards")
            w = self._writer()
            try:
                while True:
                    rows = cur.fetchmany(chunk)
                    if not rows:
                        break
                    good = [r for r in rows if self._ok_card(*r, release, now)]
                    n["refused"] += len(rows) - len(good)
                    w.execute("BEGIN IMMEDIATE")
                    try:
                        for rel, subject, field, title, ver, body, at in good:
                            old = w.execute("SELECT at FROM cards WHERE release = ? AND subject = ? AND field = ?", (rel, subject, field)).fetchone()
                            if old and old[0] >= at:
                                n["kept"] += 1
                                continue
                            w.execute("INSERT OR REPLACE INTO cards VALUES (?, ?, ?, ?, ?, ?, ?)", (rel, subject, field, title, ver, body, float(at)))
                            n["newer" if old else "added"] += 1
                        w.execute("COMMIT")
                    except BaseException:
                        w.execute("ROLLBACK")
                        raise
                    self._pause(yield_s)
            finally:
                w.close()
        finally:
            src.close()
        return n

    def get_finished(self, release: str, key: str, max_age: float, miss: list | None = None, meta: dict | None = None):
        """The finished answer for (release, key) whose newest confirmation (its time, or the builder's re-verification of
        it, finished_checked) is younger than max_age, or None."""
        with self._rd() as ok:
            r = self.db.execute("SELECT f.body, f.at, c.checked FROM finished f LEFT JOIN finished_checked c "
                                "ON c.release = f.release AND c.key = f.key WHERE f.release = ? AND f.key = ?", (release, key)).fetchone() if ok else None
        if not r:
            if miss is not None:
                miss.append("none" if ok else "busy")
            return None
        if time.time() - max(r[1], r[2] or 0.0) > max_age:
            if miss is not None:
                miss.append("age")
            return None
        self.stats["finished_hit"] += 1
        if meta is not None:
            meta["at"] = r[1]
        return json.loads(zlib.decompress(r[0]))

    def finished_at(self, release: str, key: str):
        """When the finished answer for (release, key) last CHANGED (epoch seconds), or None."""
        with self._rd() as ok:
            r = self.db.execute("SELECT at FROM finished WHERE release = ? AND key = ?", (release, key)).fetchone() if ok else None
        return float(r[0]) if r else None

    def finished_checked(self, release: str, key: str):
        """When the answer was last confirmed (max of its time and its re-verification), or None when there is none."""
        with self._rd() as ok:
            r = self.db.execute("SELECT f.at, c.checked FROM finished f LEFT JOIN finished_checked c "
                                "ON c.release = f.release AND c.key = f.key WHERE f.release = ? AND f.key = ?", (release, key)).fetchone() if ok else None
        return float(max(r[0], r[1] or 0.0)) if r else None

    def put_finished(self, release: str, key: str, value: dict) -> bool:
        """Keep a finished answer; refused (False) when it does not come back from JSON exactly as it went in."""
        text = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
        if json.loads(text) != value:
            self.stats["skip"] += 1
            return False
        with self.lock:
            # An answer that comes out the same as the stored one is not written again (2026-11-15): only its stamp (eng, pk,
            # dev) moves and its time stays, because the nightly lists publish ships every answer written since the last
            # publish, and an unchanged answer must not reach every install as a download.
            r = self.db.execute("SELECT body FROM finished WHERE release = ? AND key = ?", (release, key)).fetchone()
            if r:
                try:
                    old = json.loads(zlib.decompress(r[0]))
                except (zlib.error, ValueError):
                    old = None
                if old is not None and all(old.get(k) == value.get(k) for k in set(old) | set(value) if k not in STAMP_KEYS):
                    self.db.execute("UPDATE finished SET body = ? WHERE release = ? AND key = ?",
                                    (zlib.compress(text.encode(), 6), release, key))
                    self.db.execute("INSERT OR REPLACE INTO finished_checked VALUES (?, ?, ?)", (release, key, time.time()))   # DB-03
                    self.stats["finished_kept"] = self.stats.get("finished_kept", 0) + 1
                    return True
            self.db.execute("INSERT OR REPLACE INTO finished VALUES (?, ?, ?, ?)",
                            (release, key, zlib.compress(text.encode(), 6), time.time()))
        return True

    def put_prov(self, release: str, key: str, cand_hash: str, cand: bytes, calls: str = "[]") -> None:
        """The retrieval summary (provenance.cand_summary) of the answer for (release, key): hash, candidate url tokens and the
        base searches it ran, for the replay (/provcheck)."""
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO prov VALUES (?, ?, ?, ?, ?)", (release, key, cand_hash, cand, calls))

    def _ok_finished(self, rel, key, body, at, release, version, now) -> bool:
        try:
            ok = (rel == release and isinstance(key, str) and len(key) < 1024 and isinstance(body, bytes)
                  and len(body) < (1 << 20) and isinstance(at, float | int) and at <= now + 60)
            if ok:
                b = json.loads(zlib.decompress(body))
                ok = isinstance(b, dict) and b.get("v") == version and isinstance(b.get("results"), list)
            return ok
        except (zlib.error, ValueError):
            return False

    def _ok_curated(self, rel, key, body, at, release) -> bool:
        try:
            ok = (rel == release and isinstance(key, str) and len(key) < 1024 and isinstance(body, bytes)
                  and len(body) < (1 << 20) and isinstance(at, float | int))
            if ok:
                b = json.loads(zlib.decompress(body))
                ok = isinstance(b, dict) and isinstance(b.get("rows"), list)
            return ok
        except (zlib.error, ValueError):
            return False

    def _put_newer(self, table: str, rows, n: dict, db=None) -> None:
        """Rows (release, key, body, at) that pass their check, newer than ours, in ONE transaction (on `db`, the intake's own
        connection; on the store's connection the caller holds the lock)."""
        db = db or self.db
        for rel, key, body, at in rows:
            old = db.execute(f"SELECT at FROM {table} WHERE release = ? AND key = ?", (rel, key)).fetchone()
            if old and old[0] >= at:
                n["kept"] += 1
                continue
            db.execute(f"INSERT OR REPLACE INTO {table} VALUES (?, ?, ?, ?)", (rel, key, body, float(at)))
            n["newer" if old else "added"] += 1

    INTAKE_CHUNK = 200            # rows read, checked and written per transaction of an intake
    INTAKE_YIELD_S = 0.002        # ... and the pause after each, on top of waiting for the searches in flight (yield_hook)

    def _import_table(self, path: str, table: str, check) -> dict:
        """Rows of `table` from a file, checked, newer-wins, in bounded chunks on a connection of its own.

        (2026-11-18): this ran 1,000 rows per transaction on the store's one connection, holding the store lock for each
        chunk. A visitor's read gives up on the lock after READ_WAIT_S and computes the answer live, so during the take-in of a
        137,000-answer file half the requests took 2.8 s or more and the slowest 22.7 s (scratch engine, 18 ms median before).
        Now the lock is never taken (the write goes through the write-ahead log beside the readers), a chunk is INTAKE_CHUNK
        rows, and between chunks the intake waits for the searches in flight."""
        n = {"added": 0, "newer": 0, "kept": 0, "refused": 0}
        src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            if not src.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone():
                return n
            cur = src.execute(f"SELECT release, key, body, at FROM {table}")
            w = self._writer()
            try:
                for chunk in _batches(cur, self.INTAKE_CHUNK):
                    good = []
                    for rel, key, body, at in chunk:
                        if check(rel, key, body, at):
                            good.append((rel, key, body, at))
                        else:
                            n["refused"] += 1
                    w.execute("BEGIN IMMEDIATE")
                    try:
                        self._put_newer(table, good, n, w)
                        w.execute("COMMIT")
                    except BaseException:
                        w.execute("ROLLBACK")
                        raise
                    self._pause(self.INTAKE_YIELD_S)
            finally:
                w.close()
        finally:
            src.close()
        return n

    def import_finished(self, path: str, release: str, version: int) -> dict:
        """Finished answers of this release and layout version from a file (twin/ship.sh); newer replaces ours."""
        now = time.time()
        return self._import_table(path, "finished", lambda rel, key, body, at: self._ok_finished(rel, key, body, at, release, version, now))

    def import_verified(self, path: str, release: str) -> dict:
        """The builder's re-verification of finished answers that came out unchanged (audit DB-03). A file carries either
        verified(key, checked) (the stream to public: keys) or verified_h(h, hr) (lists for installs: 48-bit key hashes and
        the hour of the confirmation). Only rows we hold, only a later time than we know; never newer than now."""
        n = {"verified": 0, "unknown": 0}
        now = time.time()
        src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            have = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            by_key = {}
            by_hash = {}
            if "verified" in have:
                by_key = {k: float(c) for k, c in src.execute("SELECT key, checked FROM verified") if isinstance(k, str) and isinstance(c, float | int)}
            if "verified_h" in have:
                by_hash = {int(h): float(hr) * 3600.0 for h, hr in src.execute("SELECT h, hr FROM verified_h")}
        finally:
            src.close()
        if not by_key and not by_hash:
            return n
        todo = []
        with self.lock:
            cur = self.db.execute("SELECT f.key, f.at, c.checked FROM finished f LEFT JOIN finished_checked c "
                                  "ON c.release = f.release AND c.key = f.key WHERE f.release = ?", (release,))
            for key, at, chk in cur:
                t = by_key.get(key)
                if t is None and by_hash:
                    t = by_hash.get(key_hash(key))
                if t is None:
                    continue
                t = min(t, now)
                if t > max(at, chk or 0.0):
                    todo.append((release, key, t))
        n["unknown"] = max(0, len(by_key) + len(by_hash) - len(todo))
        for i in range(0, len(todo), 1000):
            with self.lock:
                self.db.execute("BEGIN IMMEDIATE")
                try:
                    self.db.executemany("INSERT OR REPLACE INTO finished_checked VALUES (?, ?, ?)", todo[i:i + 1000])
                    self.db.execute("COMMIT")
                except BaseException:
                    self.db.execute("ROLLBACK")
                    raise
        n["verified"] = len(todo)
        return n

    def get_dept(self, key: str):
        """(p, department, confidence) for a name, or None when it has not been labelled."""
        with self._rd() as ok:
            return self.db.execute("SELECT p, d, c FROM dept WHERE key = ?", (key,)).fetchone() if ok else None

    @staticmethod
    def _ok_dept(key, p, d, c, at, now) -> bool:
        return bool(isinstance(key, str) and 0 < len(key) <= 200 and isinstance(p, float | int) and 0 <= p <= 1 and isinstance(d, str)
                    and d.isalpha() and len(d) <= 24 and isinstance(c, float | int) and 0 <= c <= 1 and isinstance(at, float | int) and at <= now + 60)

    def import_dept(self, path: str) -> dict:
        """Department labels from a file (twin/dept/dept-ship.sh); a newer label replaces ours."""
        n = {"added": 0, "newer": 0, "kept": 0, "refused": 0}
        now = time.time()
        src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            has = src.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'dept'").fetchone()
            rows = src.execute("SELECT key, p, d, c, at FROM dept").fetchall() if has else []
        finally:
            src.close()
        for key, p, d, c, at in rows:
            if not self._ok_dept(key, p, d, c, at, now):
                n["refused"] += 1
                continue
            with self.lock:
                old = self.db.execute("SELECT at FROM dept WHERE key = ?", (key,)).fetchone()
                if old and old[0] >= at:
                    n["kept"] += 1
                    continue
                self.db.execute("INSERT OR REPLACE INTO dept VALUES (?, ?, ?, ?, ?)", (key, float(p), d, float(c), float(at)))
            n["newer" if old else "added"] += 1
        return n

    @staticmethod
    def check_shop(body) -> str | None:
        """None when `body` is a store table the buy section can use, else why not."""
        try:
            t = json.loads(body)
        except (TypeError, ValueError) as e:
            return f"not JSON ({e})"
        if not isinstance(t, dict) or len(str(body)) > 2_000_000:
            return "not an object, or over 2 MB"
        ids = set()
        for part in ("stores", "others"):
            rows = t.get(part, [])
            if not isinstance(rows, list) or (part == "stores" and not rows) or len(rows) > 500:
                return f"{part}: not a list, or none, or over 500"
            for s in rows:
                ok = (isinstance(s, dict) and isinstance(s.get("id"), str) and re.fullmatch(r"[a-z0-9]{2,30}", s["id"]) and isinstance(s.get("name"), str)
                      and isinstance(s.get("sub"), str) and isinstance(s.get("url"), str) and s["url"].startswith("https://")
                      and isinstance(s.get("depts"), list) and all(isinstance(d, str) for d in s["depts"]) and isinstance(s.get("on"), bool))
                if not ok:
                    return f"{part}: a malformed row ({str(s)[:80]})"
                ids.add(s["id"])
        if not isinstance(t.get("brands", []), list):
            return "brands: not a list"
        deps = t.get("departments", [])
        if not isinstance(deps, list) or any(not (isinstance(d, dict) and isinstance(d.get("id"), str) and isinstance(d.get("label"), str)) for d in deps):
            return "departments: malformed"
        return None

    def get_shop(self):
        """(at, table dict) of the stored store table, or None when none was taken in (or it cannot be read now)."""
        with self._rd() as ok:
            r = self.db.execute("SELECT at, body FROM shop_table WHERE k = 'table'").fetchone() if ok else None
        if not r:
            return None
        try:
            return float(r[0]), json.loads(r[1])
        except ValueError:
            return None

    def import_shop(self, path: str) -> dict:
        """The store table from a file's `shop_table` table (lists parts, twin/shop-ship.sh); a newer one replaces ours."""
        n = {"added": 0, "newer": 0, "kept": 0, "refused": 0}
        now = time.time()
        src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            has = src.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'shop_table'").fetchone()
            rows = src.execute("SELECT k, at, body FROM shop_table").fetchall() if has else []
        finally:
            src.close()
        for k, at, body in rows:
            if k != "table" or not isinstance(at, float | int) or at > now + 60 or self.check_shop(body) is not None:
                n["refused"] += 1
                continue
            with self.lock:
                old = self.db.execute("SELECT at FROM shop_table WHERE k = 'table'").fetchone()
                if old and old[0] >= at:
                    n["kept"] += 1
                    continue
                self.db.execute("INSERT OR REPLACE INTO shop_table VALUES ('table', ?, ?)", (float(at), body))
            n["newer" if old else "added"] += 1
        return n

    def import_curated(self, path: str, release: str) -> dict:
        """Curated rows of this release from a file (tools/curated-build.py); a row replaces ours when newer."""
        return self._import_table(path, "curated", lambda rel, key, body, at: self._ok_curated(rel, key, body, at, release))

    _LISTS_DDL = {"curated": "CREATE TABLE {t} (release TEXT NOT NULL, key TEXT NOT NULL, body BLOB NOT NULL, at REAL NOT NULL, "
                             "PRIMARY KEY (release, key)) WITHOUT ROWID",
                  "finished": "CREATE TABLE {t} (release TEXT NOT NULL, key TEXT NOT NULL, body BLOB NOT NULL, at REAL NOT NULL, "
                              "PRIMARY KEY (release, key)) WITHOUT ROWID",
                  "dept": "CREATE TABLE {t} (key TEXT PRIMARY KEY, p REAL NOT NULL, d TEXT NOT NULL, c REAL NOT NULL, at REAL NOT NULL) WITHOUT ROWID"}

    def _pause(self, s: float) -> None:
        if self.yield_hook is not None:
            self.yield_hook()
        time.sleep(s)

    def _writer(self):
        """A connection of its own for an intake: it never takes self.lock, so searches are not queued behind it."""
        w = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=30)
        w.execute(f"PRAGMA journal_size_limit={WAL_LIMIT_BYTES}")
        return w

    def wal_bytes(self) -> int:
        try:
            return os.path.getsize(self.path + "-wal")
        except OSError:
            return 0

    def shrink_wal(self, only_if_over: bool = True) -> dict:
        """Empty the write-ahead log and cut the file to WAL_LIMIT_BYTES, on a connection of its own: the store lock is not taken, so searches are
        not queued behind it (readers keep reading while a checkpoint runs; it waits at most 2 s for the ones in the middle of a read and then
        gives up until the next time). Called when an intake finishes and once at start."""
        before = self.wal_bytes()
        if only_if_over and before <= WAL_LIMIT_BYTES:
            return {"wal_before": before, "wal_after": before, "skipped": True}
        w = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=2)
        try:
            w.execute(f"PRAGMA journal_size_limit={WAL_LIMIT_BYTES}")
            busy, _log, _ckpt = w.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        except sqlite3.Error as e:
            return {"wal_before": before, "wal_after": self.wal_bytes(), "error": type(e).__name__}
        finally:
            w.close()
        return {"wal_before": before, "wal_after": self.wal_bytes(), "busy": bool(busy)}

    def _swap_lists(self, src, have, release, cur_ok, fin_ok, now, chunk: int = 1000, yield_s: float = 0.002) -> dict:
        """Replace this release's curated lists, finished answers and the department labels by the base in `src` WITHOUT blocking
        serving (2026-11-16: on buildbox a 514 MB base took the store lock for the whole replace and searches waited 4-10 s).
        The new tables are built beside the live ones on a connection of their own, 1,000 rows per short transaction with a
        pause between (readers are not blocked by a writer in WAL mode and the store lock is not taken at all); only then
        one short transaction renames them in (all or nothing: a failure before it leaves the live tables as they were).
        The old tables are emptied in chunks afterwards and dropped. Rows of other releases are carried over."""
        w = self._writer()
        n = {"reset_curated": 0, "reset_finished": 0, "reset_dept": 0}
        tabs = ("curated", "finished", "dept")
        try:
            w.execute("PRAGMA synchronous=NORMAL")
            for t in tabs:
                for suffix in ("_new", "_old"):                       # leftovers of a run that died
                    w.execute(f"DROP TABLE IF EXISTS {t}{suffix}")
                w.execute(self._LISTS_DDL[t].format(t=f"{t}_new"))
            try:
                for t, ok in (("curated", cur_ok), ("finished", fin_ok)):
                    # what is not this release's stays as it is
                    last = ("", "")
                    while True:
                        rows = w.execute(f"SELECT release, key, body, at FROM {t} WHERE release <> ? AND (release, key) > (?, ?) "
                                         f"ORDER BY release, key LIMIT {chunk}", (release, *last)).fetchall()
                        if not rows:
                            break
                        w.execute("BEGIN IMMEDIATE")
                        w.executemany(f"INSERT INTO {t}_new VALUES (?, ?, ?, ?)", rows)
                        w.execute("COMMIT")
                        last = (rows[-1][0], rows[-1][1])
                        self._pause(yield_s)
                    if t in have:
                        for part in _batches(src.execute(f"SELECT release, key, body, at FROM {t}")):
                            w.execute("BEGIN IMMEDIATE")
                            w.executemany(f"INSERT OR REPLACE INTO {t}_new VALUES (?, ?, ?, ?)", [(r, k, b, float(a)) for r, k, b, a in part if ok(r, k, b, a)])
                            w.execute("COMMIT")
                            self._pause(yield_s)
                if "dept" in have:
                    for part in _batches(src.execute("SELECT key, p, d, c, at FROM dept")):
                        w.execute("BEGIN IMMEDIATE")
                        w.executemany("INSERT OR REPLACE INTO dept_new VALUES (?, ?, ?, ?, ?)",
                                      [(k, float(p), d, float(c), float(a)) for k, p, d, c, a in part if self._ok_dept(k, p, d, c, a, now)])
                        w.execute("COMMIT")
                        self._pause(yield_s)
                # the confirmations of the rows being replaced go in chunks (they are read together with the finished rows)
                while w.execute("SELECT 1 FROM finished_checked WHERE release = ? LIMIT 1", (release,)).fetchone():
                    w.execute("BEGIN IMMEDIATE")
                    w.execute("DELETE FROM finished_checked WHERE (release, key) IN (SELECT release, key FROM finished_checked WHERE release = ? LIMIT ?)",
                              (release, chunk * 5))
                    w.execute("COMMIT")
                    self._pause(yield_s)
                n["reset_curated"] = w.execute("SELECT count(*) FROM curated WHERE release = ?", (release,)).fetchone()[0]
                n["reset_finished"] = w.execute("SELECT count(*) FROM finished WHERE release = ?", (release,)).fetchone()[0]
                n["reset_dept"] = w.execute("SELECT count(*) FROM dept").fetchone()[0]
                w.execute("BEGIN IMMEDIATE")                         # the swap: renames only, a few milliseconds
                for t in tabs:
                    w.execute(f"ALTER TABLE {t} RENAME TO {t}_old")
                    w.execute(f"ALTER TABLE {t}_new RENAME TO {t}")
                w.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(Exception):
                    w.execute("ROLLBACK")
                for t in tabs:
                    with contextlib.suppress(Exception):
                        w.execute(f"DROP TABLE IF EXISTS {t}_new")
                raise
            for t in tabs:                                           # empty the old tables in chunks, then drop them
                pk = "key" if t == "dept" else "release, key"
                while w.execute(f"SELECT 1 FROM {t}_old LIMIT 1").fetchone():
                    w.execute("BEGIN IMMEDIATE")
                    w.execute(f"DELETE FROM {t}_old WHERE ({pk}) IN (SELECT {pk} FROM {t}_old LIMIT {chunk * 5})")
                    w.execute("COMMIT")
                    self._pause(yield_s)
                w.execute(f"DROP TABLE IF EXISTS {t}_old")
        finally:
            w.close()
        return n

    def reset_lists(self, path: str, release: str, version: int | None = None) -> dict:
        """A lists BASE (install.py lists update, 2026-11-14): a file whose lists_meta table says reset=1 replaces every
        hand-picked list, finished answer and department label: what is not in it is dropped. Delta files carry no reset
        and only add or replace (import_curated / import_finished / import_dept).

        Audit DB-05 (2026-11-15): the base is validated BEFORE anything is deleted (rows of this release and, when `version`
        is given, of this layout; at least one importable row; at most 10% refused; the counts its lists_meta states), and
        the delete and the import are ONE transaction: a base that does not fit, or an import that raises, leaves the old
        rows in place. Returns {} when this is not a base, {"reset_refused": why} when it is one that does not fit, else the counts."""
        src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        now = time.time()
        try:
            have = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            meta = dict(src.execute("SELECT k, v FROM lists_meta").fetchall()) if "lists_meta" in have else {}
            if str(meta.get("reset", "")) != "1":
                return {}
            fin_ok = (lambda r, k, b, a: self._ok_finished(r, k, b, a, release, version, now)) if version is not None else (
                lambda r, k, b, a: r == release and isinstance(k, str) and isinstance(b, bytes))
            cur_ok = lambda r, k, b, a: self._ok_curated(r, k, b, a, release)   # noqa: E731
            seen = {}
            for t, ok in (("curated", cur_ok), ("finished", fin_ok)):
                good = bad = 0
                if t in have:
                    for chunk in _batches(src.execute(f"SELECT release, key, body, at FROM {t}")):
                        for row in chunk:
                            if ok(*row):
                                good += 1
                            else:
                                bad += 1
                seen[t] = (good, bad)
            for t in ("curated", "finished"):
                want = meta.get(f"rows_{t}")
                if want is not None and str(want) != str(sum(seen[t])):
                    return {"reset_refused": f"lists_meta says {want} {t} rows, the file has {sum(seen[t])}"}
            good = sum(g for g, _ in seen.values())
            bad = sum(b for _, b in seen.values())
            if good == 0:
                return {"reset_refused": f"no importable row for release {release!r}" + (f" layout {version}" if version is not None else "")}
            if bad > 0.1 * (good + bad):
                return {"reset_refused": f"{bad} of {good + bad} rows do not fit this release/layout"}
            n = self._swap_lists(src, have, release, cur_ok, fin_ok, now)
            n["imported_curated"], n["imported_finished"] = seen["curated"][0], seen["finished"][0]
            return n
        finally:
            src.close()

    def sample_queries(self, n: int) -> list[str]:
        """n random stored searches' words (for the warmer's audit of rows it did not compute itself)."""
        with self.lock:
            keys = self.db.execute("SELECT key FROM rows WHERE fp = ? AND kind = 'search' ORDER BY random() LIMIT ?",
                                   (self.fp, n)).fetchall()
        out = []
        for (k,) in keys:
            try:
                parts = json.loads(k)[1]
                if isinstance(parts, list) and parts and isinstance(parts[0], str):
                    out.append(parts[0])
            except (ValueError, IndexError, TypeError):
                pass
        return out

    def counts(self) -> dict:
        with self.lock:
            mine = self.db.execute("SELECT kind, count(*) FROM rows WHERE fp = ? GROUP BY kind", (self.fp,)).fetchall()
            other = self.db.execute("SELECT count(*) FROM rows WHERE fp <> ?", (self.fp,)).fetchone()[0]
            fresh = self.db.execute("SELECT count(*) FROM rows WHERE fp = ? AND kind = 'search' AND at > ?",
                                    (self.fp, time.time() - self.max_age)).fetchone()[0]
        # fresh: searches of this fingerprint still servable; up_s: since this engine opened the store. The outside
        # check alerts when an engine up for an hour has few fresh rows (no rebuild after a deploy, or a dead warmer).
            cur = self.db.execute("SELECT release, count(*) FROM curated GROUP BY release").fetchall()
        return {"fp": self.fp, "prev_fp": self.prev_fp, "rows": dict(mine), "other_fp_rows": other, "fresh": fresh, "curated": dict(cur),
                "up_s": int(time.time() - self.opened), **self.stats}

    def get_part(self, stage: str, key: str):
        """The part (stage, key) as the value it was stored from, or None."""
        with self.lock:
            r = self.db.execute("SELECT body FROM parts WHERE stage = ? AND key = ?", (stage, key)).fetchone()
            if r:
                self._touched.add((stage, key))
                if len(self._touched) >= 2000:
                    self._flush_touched()
        return json.loads(zlib.decompress(r[0])) if r else None

    def _flush_touched(self) -> None:
        """Record the reads of parts in one batch (the caller holds the lock)."""
        if not self._touched:
            return
        now = time.time()
        rows = [(a, b, now) for a, b in self._touched]
        self._touched = set()
        try:
            self.db.executemany("INSERT OR REPLACE INTO parts_used VALUES (?, ?, ?)", rows)
        except sqlite3.Error:
            pass                                  # a busy file costs a day of age, never an answer

    def put_part(self, stage: str, key: str, h: str, raw: bytes) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO parts VALUES (?, ?, ?, ?, ?)", (stage, key, h, zlib.compress(raw, 6), time.time()))

    def prune(self, keep_other_s: float = 2 * 86400, keep_parts_s: float = 30 * 86400, max_parts: int = 20000) -> int:
        """Drop rows of other fingerprints older than keep_other_s (a rollback within that time finds its rows), and parts
        nobody has read, or written, for keep_parts_s (audit DB-09: 7.2 KB a part, about 2.2 GB at 300k answers, and each
        stage edit orphans a stage's parts). A dropped part that an answer still names is a recompute, never a wrong answer.
        keep_parts_s <= 0 keeps every part.
        With the index parts_at: only parts WRITTEN before the cut are looked at, through the index (no body is read), and at most
        max_parts are dropped a call, oldest first: the engine calls this at every start, under the lock. Without the index (a store
        from before it, until it is made by hand): the whole table is read, as before."""
        with self.lock:
            n = self.db.execute("DELETE FROM rows WHERE fp <> ? AND at < ?", (self.fp, time.time() - keep_other_s)).rowcount
            self._flush_touched()
            if keep_parts_s > 0:
                cut = time.time() - keep_parts_s
                if self._parts_at:
                    old = self.db.execute(
                        "SELECT p.stage, p.key FROM parts p INDEXED BY parts_at WHERE p.at < ? AND coalesce((SELECT used FROM parts_used u "
                        "WHERE u.stage = p.stage AND u.key = p.key), p.at) < ? ORDER BY p.at LIMIT ?", (cut, cut, max_parts)).fetchall()
                    self.db.execute("BEGIN IMMEDIATE")
                    try:
                        self.db.executemany("DELETE FROM parts WHERE stage = ? AND key = ?", old)
                        self.db.executemany("DELETE FROM parts_used WHERE stage = ? AND key = ?", old)
                        self.db.execute("COMMIT")
                    except BaseException:
                        self.db.execute("ROLLBACK")
                        raise
                else:
                    self.db.execute("DELETE FROM parts WHERE coalesce((SELECT used FROM parts_used u WHERE u.stage = parts.stage AND u.key = parts.key), at) < ?", (cut,))
                    self.db.execute("DELETE FROM parts_used WHERE used < ?", (cut,))
        return n

    def prune_releases(self, keep: set, older_than_s: float = 14 * 86400) -> dict:
        """Finished and curated rows (and their confirmations) of releases NOT in `keep` that are older than older_than_s
        (audit DB-09: a store keeps the finished rows of every old release for ever). The engine does not call it at start:
        the release delta reads the previous release's rows, so it is called after a delta is done, with `keep` holding
        at least the new release and the one before it (twin/release_delta.py `prune`, installer/install.py lists_prune)."""
        with self.lock:
            return prune_release_rows(self.db, keep, time.time() - older_than_s)


def prune_release_rows(db, keep, cut: float) -> dict:
    """The delete behind ResultStore.prune_releases, on any sqlite3 connection (autocommit): rows of releases not in `keep`
    whose `at` is before `cut`. An empty `keep` deletes nothing (a caller that lost its release ids must not empty the store).
    One transaction: it holds the write lock for its length, readers of the other releases go on."""
    keep = tuple(keep)
    if not keep:
        return {"finished": 0, "curated": 0, "finished_checked": 0}
    q = ",".join("?" * len(keep))
    n = {}
    db.execute("BEGIN IMMEDIATE")
    try:
        for t in ("finished", "curated"):
            n[t] = db.execute(f"DELETE FROM {t} WHERE release NOT IN ({q}) AND at < ?", (*keep, cut)).rowcount
        n["finished_checked"] = db.execute(f"DELETE FROM finished_checked WHERE release NOT IN ({q}) AND NOT EXISTS "
                                           "(SELECT 1 FROM finished f WHERE f.release = finished_checked.release AND f.key = finished_checked.key)", keep).rowcount
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    return n
