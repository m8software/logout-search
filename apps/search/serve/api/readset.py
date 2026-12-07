"""What a part read, as 64-bit tokens, recorded while it is built (phase 3, stage A, step 3; design section 4.1).

A stored part is reusable after a release hop unless the hop changed something it read. The change set says which rows the hop
touched (release/update_common.ChangeSet); this module says which rows each part read, in the same words, so "which parts are
stale" is an index probe and not a guess from the answer's text.

A token is blake2b(table, key...). Two kinds of read are recorded:

  point read   one row, or the rows under one key: ("registry", doc_id), ("cards", doc_id), ("pictures", doc_id), ("names", name, kind)
               (kind "*" when a statement names the name only), ("facts", doc_id, pid), ("suggest_keys", key), ("suggest_items", doc_id),
               ("lists", cls, year), ("namesprefix", kind, prefix), ("pidmap", page id), ("registrytype", type) (the rows of one doc type: the
               hosts of the UT1-flagged sites). The change set projects its touched rows to the same tuples (twin/pipeline_sweep.py): a part
               whose token meets one is stale. A token comes from the parameters of the statement, never from the rows it returned: a row
               that enters under a key that returned nothing before meets the same token.
  scan         any other read of a table (a MATCH over the trigram index, a range, a join, a table nobody gave a key): ("*", table).
               The sweep cannot say which rows such a read looked at, so a part with a scan token is replayed when its table was touched
               by the hop, and carried when it was not.

Where it is recorded, and why there:
  * the accessors that sit IN FRONT OF the caches (reg, card, names, prefetch, titles_starting, site_claims, ivf_docs, df, cached): a read
    that a cache answers never reaches SQL, and a recorder at the SQL line would miss it. The cache layers keep the tokens of the
    computation that filled them and hand them to whoever hits them.
  * a thin sqlite3.Connection subclass: every execute() is parsed once (cached by its text) for its tables and, when it is a point read
    of a table whose key is known (KEYMAP), its key parameters. No call site changes; a statement that is not a point read is a scan.
Both are installed by activate() from stage_parts.py (SEARCH_READSET=1), by rebinding names, because lookups_release.py is hashed whole
into five stages' versions and editing it would retire every stored part on install. Off, nothing here runs and nothing is imported by a
stage.

Recording only happens inside a part being built (scope()), only on the builder; a visitor's search has no collector. Pool workers get
the collector through contextvars.copy_context(), the way _prov does.

Standard library only."""
from __future__ import annotations

import contextlib
import contextvars
import functools
import hashlib
import itertools
import re
import sqlite3
import threading

MASK = (1 << 63) - 1                           # a token fits SQLite's signed INTEGER
KEYS_MAX = 4000                                # point tokens kept per part; more and the part is a replay part (the keys are dropped, not cut)

# table -> its key columns, in the order a token holds them
# (the key of suggest_keys is (key, doc_id, pos) and a read gives its `key`, lists is (cls, year, pv, doc_id) and a read gives cls and a year range)
KEYMAP = {"registry": ("doc_id",), "cards": ("doc_id",), "pictures": ("doc_id",), "names": ("name", "kind"),
          "facts": ("doc_id", "pid"), "article_values": ("doc_id", "pid"), "tombstones": ("doc_id",),
          "suggest_keys": ("key",), "suggest_items": ("doc_id",), "lists": ("cls", "year")}
RANGE_MAX = 400                                # a BETWEEN over a key column is a point read per value up to this many values
PREFIX_MAX = 40                                # longest name prefix a token is made of: a longer read is recorded as its first 40 characters (a superset)
READS_V = 2                                    # the recorder's version, written to part_ids.reads_v (1: scans of suggest_*, lists and the page-url join; 0: no record)
# the tables the daily's writers touch (wiki_daily.py), which decide whether a part is "exact" or "replay" class
DAILY_TABLES = frozenset(KEYMAP) | {"aliases", "wiki_trgm", "wt_vocab"}
IGNORED_TABLES = frozenset(("dict", "sqlite_schema", "sqlite_master", "meta"))      # the engine's own plumbing: the string dictionary (an encoding of what the rows say), the schema, the release stamp
import os as _os
# stages the audit found a recorder gap in twice (twin/pipeline_audit.py): their parts are replay class until the recorder is fixed. SEARCH_READSET_DEMOTE=card,list
DEMOTED = frozenset(x.strip() for x in _os.environ.get("SEARCH_READSET_DEMOTE", "").split(",") if x.strip())
GLOBAL_READERS = frozenset(("base",))          # the stage that reads index-global statistics (wiki BM25, wiki vectors): design 4.2


_PREFIX_KINDS: list = []


def prefix_kinds() -> frozenset:
    """The name kinds a prefix read is ever made of (lookups_release.titles_starting is asked for N_ALIAS only, facts.py:421). The sweep gives
    prefix tokens to the names of these kinds only, so a prefix read of any other kind must be a scan, not a token nobody can meet."""
    if not _PREFIX_KINDS:
        import lookups_release
        _PREFIX_KINDS.append(frozenset((lookups_release.N_ALIAS,)))
    return _PREFIX_KINDS[0]


def note_prefix(kind, prefix) -> None:
    """A read of the names of `kind` that start with `prefix`: a token of the prefix cut to PREFIX_MAX characters (a longer read is a subset of
    it, so the token over-marks and never misses), or a scan when no token could be met: another kind, or the empty prefix (every name)."""
    if kind in prefix_kinds() and isinstance(prefix, str) and prefix:
        rec("namesprefix", kind, prefix[:PREFIX_MAX])
    else:
        scan("names")


def rtok(table: str, *key) -> int:
    """The token of a read: table and key parts, each as text (the same integer reads as the same token from a change set)."""
    h = hashlib.blake2b(digest_size=8)
    h.update(table.encode())
    for k in key:
        h.update(b"\x1f" + str(k).encode("utf-8", "replace"))
    return int.from_bytes(h.digest(), "big") & MASK


class Reads:
    """What one part (or one cached computation) read. keys: point tokens; scans: tables read other than by key; opaque: why this
    record is not complete (a cache hit with no memo, a read outside any recorder)."""
    __slots__ = ("keys", "scans", "opaque", "overflow", "handlers", "raw_scans", "tab")

    def __init__(self):
        self.tab: dict = {}                    # point token -> its table (for the counts per table; tokens of a stored part found again have "?")
        self.keys: set = set()
        self.scans: set = set()
        self.opaque: set = set()
        self.overflow = False
        self.handlers: dict = {}               # table -> {SQL id} of the scans, for the report of which handlers cost replays
        self.raw_scans: set = set()            # scan tokens of stored parts this one was built from (their tables are not known any more)

    def key(self, table: str, *key) -> None:
        if self.overflow:
            return
        t = rtok(table, *key)
        self.keys.add(t)
        self.tab.setdefault(t, table)
        if len(self.keys) > KEYS_MAX:
            self.overflow = True
            self.keys = set()
            self.tab = {}

    def scan(self, table: str, handler: str = "") -> None:
        self.scans.add(table)
        if handler:
            self.handlers.setdefault(table, set()).add(handler)

    def add_tokens(self, point, scans) -> None:
        """Tokens recorded earlier (a stored part that this one built from, found again by a hit) join this record."""
        if self.overflow:
            return
        self.keys.update(point)
        for t in point:
            self.tab.setdefault(t, "?")
        self.raw_scans.update(scans)
        if len(self.keys) > KEYS_MAX:
            self.overflow, self.keys, self.tab = True, set(), {}

    def merge(self, o: "Reads") -> None:
        if o.overflow:
            self.overflow, self.keys, self.tab = True, set(), {}
        elif not self.overflow:
            self.keys |= o.keys
            for t, name in o.tab.items():
                if self.tab.get(t, "?") == "?":
                    self.tab[t] = name
            if len(self.keys) > KEYS_MAX:
                self.overflow, self.keys, self.tab = True, set(), {}
        self.scans |= o.scans
        self.raw_scans |= o.raw_scans
        self.opaque |= o.opaque
        for t, hs in o.handlers.items():
            self.handlers.setdefault(t, set()).update(hs)

    def klass(self, stage: str) -> str:
        """exact | replay | global (design 4.1). global: the stage reads index-global statistics. replay: a scan of a table the daily
        writes, an overflowed key list, or a record that is not complete. exact: every daily-table read was by key."""
        if stage in GLOBAL_READERS:
            return "global"
        if stage in DEMOTED or self.opaque or self.overflow or (self.scans & DAILY_TABLES):
            return "replay"
        return "exact"

    def tokens(self) -> tuple:
        """(point tokens, scan tokens)"""
        return sorted(self.keys), sorted({rtok("*", t) for t in self.scans} | self.raw_scans)

    def stats(self) -> dict:
        """What this record holds, for the report of what a part costs and why it is replay class: point tokens per table, and for each
        scanned table the SQL ids that read it (all of them, a scan of a table the day does not touch included)."""
        tabs: dict = {}
        for t in self.keys:
            n = self.tab.get(t, "?")
            tabs[n] = tabs.get(n, 0) + 1
        return {"tabs": dict(sorted(tabs.items())), "scans": {t: sorted(self.handlers.get(t, ())) for t in sorted(self.scans)},
                "raw_scans": len(self.raw_scans), "opaque": sorted(self.opaque), "overflow": self.overflow}


_reads: contextvars.ContextVar = contextvars.ContextVar("reads", default=None)
_covered: contextvars.ContextVar = contextvars.ContextVar("reads_covered", default=frozenset())
_handler: contextvars.ContextVar = contextvars.ContextVar("reads_handler", default="")
_active = [False]
_late = [False]


def active() -> bool:
    return _active[0]


def current():
    return _reads.get()


def rec(table: str, *key) -> None:
    r = _reads.get()
    if r is not None:
        r.key(table, *key)


def scan(table: str) -> None:
    r = _reads.get()
    if r is not None and table not in _covered.get():
        r.scan(table, _handler.get())


_stash: contextvars.ContextVar = contextvars.ContextVar("reads_stash", default=None)


def take(stage: str):
    """The reads of the card_build that just ran in this context (the card stage stores its part itself, not through part_run), once."""
    got = _stash.get()
    if got is None or got[0] != stage:
        return None
    _stash.set(None)
    return got[1]


def _wrap_card_build():
    import sys
    mod = sys.modules.get("stage_card")
    orig = getattr(mod, "card_build", None) if mod is not None else None
    if orig is None or getattr(orig, "_readset", False):
        return False

    @functools.wraps(orig)
    def card_build(*a, **k):
        _stash.set(None)
        with scope("card") as reads:
            out = orig(*a, **k)
        if reads is not None:
            _stash.set(("card", reads))
        return out
    card_build._readset = True
    for m in list(sys.modules.values()):
        if m is not None and getattr(m, "card_build", None) is orig:
            m.card_build = card_build
    return True


def merge_hit(store, stage: str, key: str) -> None:
    """A stored part answered a build inside a scope (one part built from another): its recorded reads join the enclosing record. A stored
    part with no record makes the enclosing record incomplete."""
    r = _reads.get()
    if r is None:
        return
    got = None
    fn = getattr(store, "reads_of_part", None)
    if fn is not None:
        try:
            got = fn(stage, key)
        except Exception:  # noqa: BLE001 - a record that cannot be read is an incomplete record
            got = None
    if got is None:
        r.opaque.add(f"{stage}: a stored part with no recorded reads was used")
    else:
        r.add_tokens(*got)


@contextlib.contextmanager
def covered(*tables):
    """The reads of these tables inside the block are recorded by the caller by key: the statements under it add no scan."""
    tok = _covered.set(_covered.get() | frozenset(tables))
    try:
        yield
    finally:
        _covered.reset(tok)


@contextlib.contextmanager
def scope(stage: str = ""):
    """The reads of a part being built. Yields the Reads (or None when recording is off); on exit they are merged into the enclosing
    scope, so a part that builds another still counts what the other read."""
    if not _active[0]:
        yield None
        return
    if not _late[0]:
        _late[0] = _wrap_card_build()                # stage_card is imported after stage_parts, which activates: wrap on the first part built
    mine, parent = Reads(), _reads.get()
    tok = _reads.set(mine)
    try:
        yield mine
    finally:
        _reads.reset(tok)
        if parent is not None:
            parent.merge(mine)


# ------------------------------------------------------------------------------------------------ statements
_TABLE = re.compile(r"\b(?:FROM|JOIN)\s+([A-Za-z_][\w]*(?:\.[A-Za-z_]\w*)?)", re.I)
_WHERE = re.compile(r"\bWHERE\s+(.*?)(?:\s+ORDER\s+BY\b|\s+LIMIT\b|\s+GROUP\s+BY\b|\s*$)", re.I | re.S)
_EQ = re.compile(r"^(?:\w+\.)?(\w+)\s*=\s*(\?|-?\d+|'[^']*')$", re.I)
_IN = re.compile(r"^(?:\w+\.)?(\w+)\s+IN\s*\(([^()]*)\)$", re.I)
_BETWEEN = re.compile(r"^(?:\w+\.)?(\w+)\s+BETWEEN\s+(\?|-?\d+)\s+\x00\s+(\?|-?\d+)$", re.I)
_BETWEEN_AND = re.compile(r"(\bBETWEEN\s+(?:\?|-?\d+)\s+)AND(\s+(?:\?|-?\d+))", re.I)
_STOP = re.compile(r"\b(?:JOIN|UNION|EXCEPT|INTERSECT|SELECT)\b", re.I)
_cache: dict = {}
_cache_lock = threading.Lock()

# Statements that are keyed reads but that the parser above cannot see as such (a join, a read of two tables), named one by one: the
# normalised text -> (the key tokens it reads as a function of its parameters, the other tables it reads, which stay a scan). A statement
# that is not here and not a point read of one KEYMAP table is a scan of every table in it. Nothing is guessed from the shape of a join.
STATEMENTS = {
    # search_api.pages / sites: the url of a pages-index hit. One registry row by doc_id, joined to the hosts table (not a daily table) by the
    # row's own host_id.
    "SELECT h.origin, r.path, r.alt FROM r.registry r LEFT JOIN r.hosts h ON h.id = r.host_id WHERE r.doc_id = ?":
        (lambda params: [("registry", params[0])], ("hosts",)),
}


_named_cache: dict = {}


def _named(sql: str):
    """The STATEMENTS entry of a statement text, or None (looked up once per distinct text)."""
    if sql in _named_cache:
        return _named_cache[sql]
    got = STATEMENTS.get(" ".join(sql.split()))
    with _cache_lock:
        if len(_named_cache) > 20000:
            _named_cache.clear()
        _named_cache[sql] = got
    return got


def _unquote(x: str):
    x = x.strip()
    if x.startswith("'"):
        return x[1:-1]
    return int(x)


def parse_statement(sql: str) -> tuple:
    """(tables, point) for a statement. tables: the table names it reads, schema prefix dropped. point: None, or
    (table, [(column, ("?", param index) | ("lit", value) | ("in", [("?", index) | ("lit", value), ...]) | ("between", lo, hi))]) when the
    statement reads one KEYMAP table by the equality, IN or BETWEEN conditions of its WHERE and nothing else, so its key parameters are the
    row's key."""
    with _cache_lock:
        got = _cache.get(sql)
    if got is not None:
        return got
    tables = [t.split(".")[-1] for t in _TABLE.findall(sql)]
    point = None
    if len(set(tables)) == 1 and tables[0] in KEYMAP and len(_STOP.findall(sql)) <= 1:
        m = _WHERE.search(sql)
        if m:
            base = sql[:m.start(1)].count("?")
            conds, n, rest = {}, 0, _BETWEEN_AND.sub(lambda g: g.group(1) + "\x00" + g.group(2), m.group(1))      # BETWEEN's own AND is not a conjunction
            for part in re.split(r"\s+AND\s+", rest, flags=re.I):
                part = part.strip()
                e, i, bt = _EQ.match(part), _IN.match(part), _BETWEEN.match(part)
                if e:
                    v = e.group(2)
                    if v == "?":
                        conds[e.group(1).lower()] = ("?", base + n)
                        n += 1
                    else:
                        conds[e.group(1).lower()] = ("lit", _unquote(v))
                elif bt:
                    ends = []
                    for v in (bt.group(2), bt.group(3)):
                        if v == "?":
                            ends.append(("?", base + n))
                            n += 1
                        else:
                            ends.append(("lit", _unquote(v)))
                    conds[bt.group(1).lower()] = ("between", ends[0], ends[1])
                elif i:
                    items = []
                    for x in i.group(2).split(","):
                        x = x.strip()
                        if x == "?":
                            items.append(("?", base + n))
                            n += 1
                        elif x:
                            items.append(("lit", _unquote(x)))
                    conds[i.group(1).lower()] = ("in", items)
                else:
                    n += part.count("?")          # a filter on another column narrows the rows of the key, it adds no row to the read
            key_cols = KEYMAP[tables[0]]
            have = [c for c in key_cols if c in conds]
            if have and have == list(key_cols[:len(have)]):
                point = (tables[0], [(c, conds[c]) for c in have])
    out = (tuple(tables), point)
    with _cache_lock:
        if len(_cache) > 20000:
            _cache.clear()
        _cache[sql] = out
    return out


def _vals(spec, params):
    kind = spec[0]
    if kind == "?":
        return [params[spec[1]]] if spec[1] < len(params) else None
    if kind == "lit":
        return [spec[1]]
    if kind == "between":
        lo, hi = (_vals(x, params) for x in spec[1:])
        if lo is None or hi is None:
            return None
        try:
            lo, hi = int(lo[0]), int(hi[0])
        except (TypeError, ValueError):
            return None
        if hi < lo:
            return []
        return list(range(lo, hi + 1)) if hi - lo < RANGE_MAX else None
    out = []
    for it in spec[1]:
        got = _vals(it, params)
        if got is None:
            return None
        out += got
    return out


def note_sql(r: Reads, sql: str, params=()) -> None:
    """Record what one statement read into `r`."""
    named = _named(sql)
    if named is not None:
        fn, others = named
        try:
            for table, *key in fn(params):
                r.key(table, *key)
        except (IndexError, KeyError, TypeError):
            others = tuple(t.split(".")[-1] for t in _TABLE.findall(sql))        # parameters missing: every table of it is a scan, never nothing
        cov = _covered.get()
        for t in others:
            if t not in cov and t not in IGNORED_TABLES:
                r.scan(t, _handler.get())
        return
    tables, point = parse_statement(sql)
    cov = _covered.get()
    if point is not None:
        table, conds = point
        try:
            cols = [_vals(spec, params) for _c, spec in conds]
        except (IndexError, KeyError, TypeError):
            cols = [None]
        if all(c is not None for c in cols):
            width = len(KEYMAP[table])
            n = 1
            for c in cols:
                n *= max(1, len(c))
            if n > KEYS_MAX and len(cols) > 1 and len(cols[0]) <= KEYS_MAX:
                # too many (name, kind) pairs: the first key column alone is a superset (every row of that name), and the change set gives that token too
                cols, n = cols[:1], len(cols[0])
            if n <= KEYS_MAX:
                for combo in itertools.product(*cols):
                    r.key(table, *combo, *(["*"] * (width - len(combo))))
                return
    for t in dict.fromkeys(tables):
        if t not in cov and t not in IGNORED_TABLES:
            r.scan(t, _handler.get())


class RecordingConnection(sqlite3.Connection):
    """A sqlite3 connection that tells the current collector what each statement read. Without a collector it is the plain connection."""

    def execute(self, sql, parameters=(), /):
        r = _reads.get()
        if r is not None:
            note_sql(r, sql, parameters)
        return super().execute(sql, parameters)


class _Sqlite3Shim:
    """Stands for the `sqlite3` module inside lookups_release / facts: connect() makes a RecordingConnection, everything else is sqlite3's."""

    def __init__(self, real):
        self._real = real

    def connect(self, *a, **k):
        k.setdefault("factory", RecordingConnection)
        return self._real.connect(*a, **k)

    def __getattr__(self, n):
        return getattr(self._real, n)


# ------------------------------------------------------------------------------------------------ the accessors
def _wrap(cls, name, before, cover=()):
    """cls.name runs `before(self, *args)` first (it records the keys), inside covered(*cover) when given."""
    orig = getattr(cls, name)
    if getattr(orig, "_readset", False):
        return

    @functools.wraps(orig)
    def w(self, *a, **k):
        if _reads.get() is None:
            return orig(self, *a, **k)
        before(self, *a, **k)
        if cover:
            with covered(*cover):
                return orig(self, *a, **k)
        return orig(self, *a, **k)
    w._readset = True
    setattr(cls, name, w)


def _prefetch(cls):
    """prefetch(pairs) reads one statement for many (name, kind): each pair is a point read of names. `pairs` may be a generator, so it is listed first."""
    orig = cls.prefetch
    if getattr(orig, "_readset", False):
        return

    @functools.wraps(orig)
    def w(self, pairs):
        if _reads.get() is None:
            return orig(self, pairs)
        pairs = list(pairs)
        for n, k in {(n, k) for n, k in pairs if n}:
            rec("names", n, k)
        with covered("names"):
            return orig(self, pairs)
    w._readset = True
    cls.prefetch = w


def _wrap_handler(cls):
    """ReleaseLookups.execute(sql, params): the SQL id (the constant's name in search_api) is the handler the report counts scans under."""
    orig = cls.execute
    if getattr(orig, "_readset", False):
        return
    names: dict = {}

    @functools.wraps(orig)
    def w(self, sql, params=None):
        if _reads.get() is None:
            return orig(self, sql, params)
        if not getattr(self, "_rs_h", False):
            # the handler table holds bound methods made when the instance was built: an instance that is older than activate() would keep the originals
            for k, fn in list(self.h.items()):
                f = getattr(fn, "__func__", None)
                if f is not None and getattr(fn, "__self__", None) is self and getattr(getattr(type(self), f.__name__, None), "_readset", False):
                    self.h[k] = getattr(self, f.__name__)
            self._rs_h = True
        if not names:
            for n, v in vars(self.s).items():
                if isinstance(v, str) and n.endswith("_SQL"):
                    names.setdefault(v, n)
        tok = _handler.set(names.get(sql, "kinds" if sql not in self.h else "?"))
        try:
            return orig(self, sql, params)
        finally:
            _handler.reset(tok)
    w._readset = True
    cls.execute = w


def _site_claims(cls):
    """site_claims(host) caches what its cards, names and registry rows gave: the tokens of the computation that filled the cache go
    to every caller that hits it."""
    orig = cls.site_claims
    if getattr(orig, "_readset", False):
        return
    memo: dict = {}

    @functools.wraps(orig)
    def w(self, host):
        outer = _reads.get()
        if outer is None:
            return orig(self, host)
        sub = Reads()
        tok = _reads.set(sub)
        try:
            out = orig(self, host)
        finally:
            _reads.reset(tok)
        if sub.keys or sub.scans or sub.overflow:
            memo[(id(self), host)] = sub
        got = memo.get((id(self), host))
        if got is None:
            outer.opaque.add("site_claims: cache hit with no recorded reads")
        else:
            outer.merge(got)
        return out
    w._readset = True
    cls.site_claims = w


def wrap_cached(orig):
    """search_api.cached(key, compute, static): the reads of the computation that filled an entry are kept with the key and handed to
    every request that hits it. A hit on an entry nobody recorded (filled before recording began, or the memo was cleared) is opaque."""
    memo: dict = {}
    lock = threading.Lock()

    @functools.wraps(orig)
    def cached(key, compute, static=False):
        outer = _reads.get()
        sub, ran = Reads(), [False]

        def compute2():
            ran[0] = True
            tok = _reads.set(sub)
            try:
                return compute()
            finally:
                _reads.reset(tok)
        out = orig(key, compute2, static)
        try:
            hash(key)
        except TypeError:
            if outer is not None:
                outer.opaque.add("cached: unhashable key")
            return out
        with lock:
            if ran[0]:
                if len(memo) > 50000:
                    memo.clear()
                memo[key] = sub
            got = memo.get(key)
        if outer is not None:
            if got is not None:
                outer.merge(got)
            else:
                outer.opaque.add("cached: hit with no recorded reads")
        return out
    cached._readset = True
    return cached


def _wrap_function(mod, name, before):
    """mod.name(...) records `before()` first, wherever the name is bound (a module that did `from search_api import name` keeps the original otherwise)."""
    orig = getattr(mod, name)
    if getattr(orig, "_readset", False):
        return

    @functools.wraps(orig)
    def w(*a, **k):
        if _reads.get() is not None:
            before()
        return orig(*a, **k)
    w._readset = True
    import sys
    for m in list(sys.modules.values()):
        if m is not None and getattr(m, name, None) is orig:
            setattr(m, name, w)


def activate(search_api=None) -> dict:
    """Install the recorder. Returns what was patched (for the log and the tests). Safe to call twice."""
    import lookups_release as lr
    import facts as fx
    done = {}
    lr.sqlite3 = _Sqlite3Shim(sqlite3) if not isinstance(lr.sqlite3, _Sqlite3Shim) else lr.sqlite3
    fx.sqlite3 = _Sqlite3Shim(sqlite3) if not isinstance(fx.sqlite3, _Sqlite3Shim) else fx.sqlite3
    L = lr.ReleaseLookups
    _wrap(L, "reg", lambda self, d: rec("registry", d))
    _wrap(L, "card", lambda self, d: rec("cards", d))
    _prefetch(L)
    _wrap(L, "names", lambda self, name, kind: rec("names", name, kind), cover=("names",))
    _wrap(L, "titles_starting", lambda self, prefix, kind, limit: note_prefix(kind, prefix), cover=("names",))
    _wrap(L, "ivf_docs", lambda self, p: [rec("pidmap", i) for i in p["ids"]])
    _wrap(L, "df", lambda self, vocab, g: scan({"wt_vocab": "wiki_trgm", "lt_vocab": "label_trgm"}.get(vocab, vocab)))
    # junk() reads the sites with ut1 >= 1 and the registry row of each (its key = the host), once per process, then keeps the list: a later part
    # must still record both. The registry rows are the rows of the SITE type: no fixed key list, so the token is the type.
    _wrap(L, "junk", lambda self, _p=None: (scan("sites"), rec("registrytype", lr.SITE)))
    _wrap(L, "yt_index", lambda self: scan("youtube"))
    _wrap(L, "candidates", lambda self, fts, *a, **k: scan(fts.split(".")[-1]))
    _wrap(L, "fuzzy_candidates", lambda self, fts, *a, **k: scan(fts.split(".")[-1]))
    _site_claims(L)
    _wrap_handler(L)
    done["lookups"] = True
    done["card_build"] = _wrap_card_build()
    if search_api is not None and not getattr(search_api.cached, "_readset", False):
        orig = search_api.cached
        new = wrap_cached(orig)
        search_api.cached = new
        import sys
        for m in list(sys.modules.values()):
            if m is not None and getattr(m, "cached", None) is orig:
                m.cached = new
        done["cached"] = True
        # search_api's own hourly memo of the UT1 junk hosts (a sites read): a hit never reaches the SQL
        for fn in ("junk_domains", "junk_domains_ut1"):
            _wrap_function(search_api, fn, lambda: (scan("sites"), rec("registrytype", lr.SITE)))
    _active[0] = True
    return done


class Report:
    """How many parts are exact, replay or global class, and which SQL handlers (the SQL constants of search_api, run through
    ReleaseLookups.execute) made the replay ones, over a set of recorded parts. The design's step 3 asks for it on 2,000 names: if most
    parts come out replay, the key-level sites must grow before anything is built on the class."""

    def __init__(self):
        self.n = {}                                # stage -> {"exact": n, "replay": n, "global": n}
        self.handlers: dict = {}                   # SQL id -> parts whose daily-table scan ran under it
        self.tables: dict = {}                     # daily table -> parts that scanned it
        self.opaque: dict = {}                     # why -> parts

    def add(self, stage: str, r: Reads) -> str:
        c = r.klass(stage)
        self.n.setdefault(stage, {"exact": 0, "replay": 0, "global": 0})[c] += 1
        for t in r.scans & DAILY_TABLES:
            self.tables[t] = self.tables.get(t, 0) + 1
            for h in r.handlers.get(t, ()) or ("(outside a handler)",):
                self.handlers[h] = self.handlers.get(h, 0) + 1
        for why in r.opaque:
            self.opaque[why] = self.opaque.get(why, 0) + 1
        return c

    def share(self, stage: str, cls: str = "replay") -> float:
        row = self.n.get(stage) or {}
        total = sum(row.values())
        return row.get(cls, 0) / total if total else 0.0

    def to_dict(self) -> dict:
        return {"parts": self.n, "replay_share": {s: round(self.share(s), 4) for s in self.n},
                "daily_table_scans": dict(sorted(self.tables.items())), "scan_handlers": dict(sorted(self.handlers.items(), key=lambda x: -x[1])),
                "opaque": self.opaque}
