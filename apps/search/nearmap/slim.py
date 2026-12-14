#!/usr/bin/env python3
"""One light map file for the Nearby map: basemap.pmtiles (utility/maptiles/build.sh) -> nearmap.sqlite.

  slim.py basemap.pmtiles nearmap.sqlite [--minzoom 8] [--maxzoom 13] [--workers 4]

Keeps the zooms a Nearby map is drawn at and only the layers serve/api/nearmap.py draws; buildings, house numbers, shops and land use go.
Table tiles(id INTEGER PRIMARY KEY, data BLOB, same INTEGER): id = z<<58 | x<<29 | y, data = zlib of the vector tile, or NULL and
`same` = the id of the tile that holds the same body. Standard library only.
"""
import argparse, gzip, json, mmap, os, sqlite3, struct, sys, time, zlib
from multiprocessing import Pool

ROADS = (b"motorway", b"trunk", b"primary", b"secondary", b"tertiary", b"minor")
KEEP = {                                       # layer -> (tags kept, classes kept or None for all)
    b"water": ((), None), b"park": ((), None), b"waterway": ((b"class",), (b"river", b"canal")), b"landcover": ((b"class",), (b"wood", b"grass")),
    b"transportation": ((b"class", b"service"), ROADS + (b"rail",)), b"transportation_name": ((b"class", b"name", b"ref"), ROADS),
    b"place": ((b"class", b"name", b"name:latin", b"rank"), (b"city", b"town", b"village", b"suburb", b"neighbourhood", b"hamlet")),
    b"boundary": ((b"admin_level", b"maritime"), None)}


def varint(b, i):
    r = s = 0
    while True:
        c = b[i]; i += 1
        r |= (c & 127) << s
        if c < 128:
            return r, i
        s += 7


def directory(raw):
    """PMTiles v3 directory -> [(tile id, offset, length, run length)]"""
    b = gzip.decompress(raw)
    n, i = varint(b, 0)
    cols = []
    for _ in range(4):
        col = []
        for _ in range(n):
            v, i = varint(b, i)
            col.append(v)
        cols.append(col)
    out, tid, off = [], 0, 0
    for k in range(n):
        tid += cols[0][k]
        off = out[-1][1] + out[-1][2] if cols[3][k] == 0 else cols[3][k] - 1
        out.append((tid, off, cols[2][k], cols[1][k]))
    return out


def zxy(tid):
    """Hilbert tile id -> z, x, y"""
    z, acc = 0, 0
    while acc + (1 << (2 * z)) <= tid:
        acc += 1 << (2 * z); z += 1
    t, x, y, s = tid - acc, 0, 0, 1
    while s < (1 << z):
        rx = 1 & (t // 2); ry = 1 & (t ^ rx)
        if ry == 0:
            if rx == 1:
                x, y = s - 1 - x, s - 1 - y
            x, y = y, x
        x += s * rx; y += s * ry; t //= 4; s *= 2
    return z, x, y


def vi(v):
    o = bytearray()
    while v > 127:
        o.append(v & 127 | 128); v >>= 7
    o.append(v)
    return bytes(o)


def ld(f, b):
    return vi(f << 3 | 2) + vi(len(b)) + b


def fields(b):
    """(field number, wire type, value) of a protobuf message"""
    i, n = 0, len(b)
    while i < n:
        t, i = varint(b, i)
        w = t & 7
        if w == 0:
            v, i = varint(b, i)
        else:
            ln, i = varint(b, i) if w == 2 else (8 if w == 1 else 4, i)
            v = b[i:i + ln]; i += ln
        yield t >> 3, w, v


def slim_layer(raw):
    """One layer with only the features nearmap.py draws and only the tags it reads; b"" when nothing is left."""
    name, extent, keys, vals, feats = b"", 4096, [], [], []
    for f, _w, v in fields(raw):
        if f == 1:
            name = v
            if name not in KEEP: return b""
        elif f == 2: feats.append(v)
        elif f == 3: keys.append(v)
        elif f == 4: vals.append(v)
        elif f == 5: extent = v
    tags_kept, classes = KEEP[name]
    want = {ld(1, c) for c in classes} if classes else None
    kmap, vmap, out = {}, {}, []
    for ft in feats:
        typ, tags, geom = 0, b"", b""
        for f, _w, v in fields(ft):
            if f == 2: tags = v
            elif f == 3: typ = v
            elif f == 4: geom = v
        i, kept, cls = 0, [], None
        while i < len(tags):
            k, i = varint(tags, i); v, i = varint(tags, i)
            if keys[k] == b"class": cls = vals[v]
            if keys[k] in tags_kept: kept.append((keys[k], vals[v]))
        if want is not None and cls not in want:
            continue
        t = b"".join(vi(kmap.setdefault(k, len(kmap))) + vi(vmap.setdefault(v, len(vmap))) for k, v in kept)
        out.append(ld(2, (ld(2, t) if t else b"") + vi(3 << 3) + vi(typ) + ld(4, geom)))
    if not out:
        return b""
    return ld(3, ld(1, name) + b"".join(out) + b"".join(ld(3, k) for k in kmap) + b"".join(ld(4, v) for v in vmap) + vi(5 << 3) + vi(extent) + vi(15 << 3) + vi(2))


def slim(raw):
    b = gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw
    out = b"".join(slim_layer(v) for f, _w, v in fields(b) if f == 3)
    return zlib.compress(out, 9) if out else b""


def _init(path):
    global MM
    MM = mmap.mmap(os.open(path, os.O_RDONLY), 0, access=mmap.ACCESS_READ)


def _work(job):
    return [(key, slim(MM[o:o + n])) for key, o, n in job]


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("src"); ap.add_argument("out")
    ap.add_argument("--minzoom", type=int, default=8); ap.add_argument("--maxzoom", type=int, default=13)
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()
    _init(a.src)
    if MM[:8] != b"PMTiles\x03":
        sys.exit(f"{a.src}: not a PMTiles v3 file")
    root_o, root_n, meta_o, meta_n, leaf_o, _ln, data_o, _dn = struct.unpack("<8Q", MM[8:72])
    meta = json.loads(gzip.decompress(MM[meta_o:meta_o + meta_n]))
    lo = sum(1 << (2 * z) for z in range(a.minzoom)); hi = sum(1 << (2 * z) for z in range(a.maxzoom + 1))

    def walk(entries):
        for k, (tid, off, n, run) in enumerate(entries):
            if tid >= hi:
                return
            if run == 0:
                if k + 1 < len(entries) and entries[k + 1][0] <= lo:
                    continue
                yield from walk(directory(MM[leaf_o + off:leaf_o + off + n]))
            else:
                for t in range(max(tid, lo), min(tid + run, hi)):
                    z, x, y = zxy(t)
                    yield z << 58 | x << 29 | y, data_o + off, n

    def jobs():
        batch = []
        for e in walk(directory(MM[root_o:root_o + root_n])):
            batch.append(e)
            if len(batch) == 500:
                yield batch; batch = []
        if batch:
            yield batch

    part = a.out + ".part"
    if os.path.exists(part):
        os.unlink(part)
    db = sqlite3.connect(part, isolation_level=None)
    db.execute("PRAGMA page_size=4096"); db.execute("PRAGMA journal_mode=OFF"); db.execute("PRAGMA synchronous=OFF"); db.execute("PRAGMA cache_size=-200000")
    # one body for tiles that are the same (open water, empty land): tiles.data is NULL and `same` names the tile that holds it
    db.execute("CREATE TABLE tiles (id INTEGER PRIMARY KEY, data BLOB, same INTEGER)"); db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID")
    t0, n, first = time.time(), 0, {}
    with Pool(a.workers, _init, (a.src,)) as pool:
        db.execute("BEGIN")
        for rows in pool.imap(_work, jobs(), chunksize=4):
            rows = [r for r in rows if r[1]]
            for key, data in rows:
                same = first.setdefault(data, key) if len(data) < 300 else key
                db.execute("INSERT INTO tiles VALUES (?, ?, ?)", (key, data, None) if same == key else (key, None, same))
            n += len(rows)
        for k, v in (("minzoom", a.minzoom), ("maxzoom", a.maxzoom), ("attribution", "© OpenMapTiles © OpenStreetMap contributors"),
                     ("osm_date", meta.get("planetiler:osm:osmosisreplicationtime", "")), ("tiles", n)):
            db.execute("INSERT INTO meta VALUES (?, ?)", (k, str(v)))
        db.execute("COMMIT")
    db.close(); os.replace(part, a.out)
    print(f"nearmap: {n} tiles, {os.path.getsize(a.out) / 1e9:.2f} GB, {time.time() - t0:.0f} s")


if __name__ == "__main__":
    main()
