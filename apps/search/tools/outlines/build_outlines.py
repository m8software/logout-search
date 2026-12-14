#!/usr/bin/env python3
"""Build the outlines file (areas.sqlite) from the US Census cartographic boundary files.

    build_outlines.py ZIP_DIR OUT.sqlite [--year 2025]

ZIP_DIR holds cb_<year>_us_{county,cousub,place}_500k.zip from https://www2.census.gov/geo/tiger/GENZ<year>/shp/
(US government work, public domain). The 1:500,000 files are already simplified and cut at the shoreline. States are not
read: every county row names its state. Standard library only. Read by serve/api/outlines.py.
"""
import argparse
import os
import re
import sqlite3
import struct
import sys
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "serve", "api"))
import outlines  # noqa: E402

# the stamp every SQLite file of a release carries (release_check.py and release_v1.sqlguard_file refuse a file without it)
FORMAT_VERSION, APPLICATION_ID = 1, 0x6C6F7331
LAYERS = ((outlines.COUNTY, "county"), (outlines.TOWNSHIP, "cousub"), (outlines.PLACE, "place"))


# What people call it, where the Census name is something else.
USUAL = {("ID", "Boise City"): "Boise", ("HI", "Urban Honolulu"): "Honolulu"}


def usual_name(state: str, name: str, full: str) -> str:
    """"Indianapolis city (balance)" -> "Indianapolis"; "Nashville-Davidson metropolitan government (balance)" ->
    "Nashville"; "Lexington-Fayette" (urban county) -> "Lexington". Other names, "Winston-Salem" too, are unchanged."""
    if (state, name) in USUAL:
        return USUAL[(state, name)]
    if re.search(r"\(balance\)|government|urban county", full) or re.search(r"[-/,].* County$", name):
        name = re.sub(r" city$", "", re.split(r"[-/,]| \(balance\)", name)[0].strip())
        name = re.sub(r" (?:unified|consolidated|metro(?:politan)?) government$", "", name)
    return name


def dbf(b: bytes):
    n, head, size = struct.unpack("<IHH", b[4:12])
    fields, off, i = [], 1, 32
    while b[i] != 0x0D:
        fields.append((b[i:i + 11].split(b"\0")[0].decode(), off, b[i + 16]))
        off += b[i + 16]
        i += 32
    for k in range(n):
        r = b[head + k * size:head + (k + 1) * size]
        yield {f: r[o:o + ln].decode("utf-8").strip() for f, o, ln in fields}


def shp(b: bytes):
    i = 100
    while i < len(b):
        ln = struct.unpack(">I", b[i + 4:i + 8])[0] * 2
        kind = struct.unpack("<I", b[i + 8:i + 12])[0]
        if kind != 5:
            raise SystemExit(f"shape type {kind}, expected 5 (polygon)")
        np, nn = struct.unpack("<II", b[i + 44:i + 52])
        parts = list(struct.unpack(f"<{np}I", b[i + 52:i + 52 + 4 * np])) + [nn]
        at = i + 52 + 4 * np
        c = struct.unpack(f"<{2 * nn}d", b[at:at + 16 * nn])
        rings = []
        for s, e in zip(parts, parts[1:]):
            r = []
            for k in range(s, e):
                p = (round(c[2 * k] * outlines.SCALE), round(c[2 * k + 1] * outlines.SCALE))
                if not r or r[-1] != p:
                    r.append(p)
            if len(r) > 1 and r[0] == r[-1]:
                r.pop()
            if len(r) >= 3:
                rings.append(r)
        yield rings
        i += 8 + ln


def build(src: str, out: str, year: int) -> None:
    tmp = out + ".partial"
    if os.path.exists(tmp):
        os.remove(tmp)
    db = sqlite3.connect(tmp)
    db.executescript("""PRAGMA page_size = 4096;
        CREATE TABLE area(id INTEGER PRIMARY KEY, level INT, geoid TEXT, name TEXT, full_name TEXT, state TEXT, county TEXT,
                          lsad TEXT, key TEXT, shape BLOB);
        CREATE VIRTUAL TABLE box USING rtree(id, x0, x1, y0, y1);
        CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID;""")
    db.execute(f"PRAGMA application_id = {APPLICATION_ID}")
    db.execute(f"PRAGMA user_version = {FORMAT_VERSION}")
    aid = 0
    for level, layer in LAYERS:
        stem = f"cb_{year}_us_{layer}_500k"
        with zipfile.ZipFile(os.path.join(src, stem + ".zip")) as z:
            rows, shapes = list(dbf(z.read(stem + ".dbf"))), list(shp(z.read(stem + ".shp")))
        if len(rows) != len(shapes):
            raise SystemExit(f"{stem}: {len(rows)} rows, {len(shapes)} shapes")
        pts = 0
        for a, rings in sorted(zip(rows, shapes), key=lambda t: t[0]["GEOID"]):
            aid += 1
            xs, ys = [p[0] for r in rings for p in r], [p[1] for r in rings for p in r]
            pts += len(xs)
            s, name = outlines.SCALE, usual_name(a["STUSPS"], a["NAME"], a["NAMELSAD"])
            db.execute("INSERT INTO area VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (aid, level, a["GEOID"], name, a["NAMELSAD"], a["STUSPS"], a.get("NAMELSADCO", ""), a["LSAD"],
                        outlines.key(name) if level != outlines.COUNTY else None, outlines.encode(rings)))
            db.execute("INSERT INTO box VALUES (?,?,?,?,?)", (aid, min(xs) / s, max(xs) / s, min(ys) / s, max(ys) / s))
        print(f"{layer}: {len(rows)} outlines, {pts} points")
    db.executemany("INSERT INTO meta VALUES (?,?)", [("role", "areas"), ("built_release", f"census-{year}"), ("schema", "1"), ("source", f"US Census Bureau cartographic boundary files {year}, 1:500,000"),
                                                    ("licence", "Public domain (US government work)"), ("year", str(year))])
    db.execute("CREATE INDEX area_key ON area(key) WHERE key IS NOT NULL")
    db.commit()
    db.execute("VACUUM")
    db.close()
    os.replace(tmp, out)
    print(f"{out}: {os.path.getsize(out) / 1e6:.1f} MB")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("src")
    ap.add_argument("out")
    ap.add_argument("--year", type=int, default=2025)
    o = ap.parse_args()
    build(o.src, o.out, o.year)
