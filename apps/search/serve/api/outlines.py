"""Which state, county and township a point is in, from the release's outlines file.

    Outlines("areas.sqlite").at(lat, lon) -> {"state": "NJ", "county": "Burlington County", "county_name": "Burlington",
        "township": "Pemberton", "place": "Cedar Mills", "incorporated": False, "town": "Pemberton", "exact": True} | None

The file (tools/outlines/build_outlines.py) holds US Census county, county-subdivision and place outlines, public domain.
An R-tree of bounding boxes picks the few shapes near the point; each is then tested edge by edge. Standard library only,
read-only, no network: the point never leaves the process, and nothing here logs it.

`town` is the body that governs the point: the incorporated place when there is one, else the township; None where the
subdivision governs nothing (GOVERNS) and no incorporated place holds the point.
A point in no county (a bridge, a pier, the river) takes the nearest county within NEAR_KM and says exact=False.
"""
import math
import os
import re
import sqlite3
import threading
import zlib

COUNTY, TOWNSHIP, PLACE = 1, 2, 3
FILE = "areas.sqlite"   # in the release folder
SCALE = 100000          # 1e-5 degree, about 1 m
NEAR_KM = 8.0
CDP = "57"              # Census LSAD code of a census designated place: a name on the map, no government
# County subdivisions that are a government. The rest are census divisions, precincts, numbered districts, barrios; the
# townships of Arkansas and North Carolina are lines on a map without one.
GOVERNS = {"township", "town", "city", "borough", "village", "plantation"}
NO_TOWNSHIP_GOV = {"AR", "NC"}


def encode(rings) -> bytes:
    """Rings of integer (lon, lat) points -> zlib(varints): ring count, then per ring its length and zigzag deltas."""
    out = bytearray()

    def put(n):
        while n > 127:
            out.append(n & 127 | 128)
            n >>= 7
        out.append(n)
    put(len(rings))
    for r in rings:
        put(len(r))
        px = py = 0
        for x, y in r:
            for d in (x - px, y - py):
                put(d << 1 if d >= 0 else (-d << 1) - 1)
            px, py = x, y
    return zlib.compress(bytes(out), 9)


def decode(blob: bytes) -> list:
    b, i = zlib.decompress(blob), 0

    def get():
        nonlocal i
        n = s = 0
        while True:
            c = b[i]
            i += 1
            n |= (c & 127) << s
            if c < 128:
                return n
            s += 7
    rings = []
    for _ in range(get()):
        r, x, y = [], 0, 0
        for _ in range(get()):
            d = get()
            x += d >> 1 if not d & 1 else -((d + 1) >> 1)
            d = get()
            y += d >> 1 if not d & 1 else -((d + 1) >> 1)
            r.append((x, y))
        rings.append(r)
    return rings


def inside(rings, x: float, y: float) -> bool:
    """Even-odd over every ring, so holes and separate parts need no special case."""
    c = False
    for r in rings:
        px, py = r[-1]
        for qx, qy in r:
            if (qy > y) != (py > y) and x < (px - qx) * (y - qy) / (py - qy) + qx:
                c = not c
            px, py = qx, qy
    return c


def edge_km(rings, x: float, y: float) -> float:
    """Distance from the point to the nearest edge, km (flat earth: only used within a few km)."""
    kx, ky = 111.32 * math.cos(math.radians(y / SCALE)) / SCALE, 111.32 / SCALE
    best = math.inf
    for r in rings:
        ax, ay = (r[-1][0] - x) * kx, (r[-1][1] - y) * ky
        for q in r:
            bx, by = (q[0] - x) * kx, (q[1] - y) * ky
            dx, dy = bx - ax, by - ay
            n = dx * dx + dy * dy
            t = 0.0 if n == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / n))
            best = min(best, (ax + t * dx) ** 2 + (ay + t * dy) ** 2)
            ax, ay = bx, by
    return math.sqrt(best)


def key(name: str) -> str:
    """towns.city_key: lower case, letters and digits only; "St." and "Saint", "Mt." and "Mount", "Ft." and "Fort" are one."""
    k = re.sub(r"[^a-z0-9 ]", "", name.lower())
    k = re.sub(r"^(st|mt|ft) ", lambda m: {"st": "saint", "mt": "mount", "ft": "fort"}[m.group(1)], k)
    return k.replace(" ", "")


def load(path: str):
    """The release's outlines, or None for a release without them (the callers keep their older rule)."""
    return Outlines(path) if os.path.isfile(path) else None


class Outlines:
    SQL = ("SELECT a.level, a.name, a.full_name, a.state, a.county, a.lsad, a.shape FROM box b JOIN area a ON a.id = b.id "
           "WHERE b.x0 <= ? AND b.x1 >= ? AND b.y0 <= ? AND b.y1 >= ?")

    def __init__(self, path: str):
        self._uri = f"file:{path}?mode=ro&immutable=1"
        self._local = threading.local()
        self._db().execute("SELECT 1 FROM area LIMIT 1").fetchone()     # a missing or foreign file fails here, not in a search

    def _db(self):
        if not hasattr(self._local, "db"):
            self._local.db = sqlite3.connect(self._uri, uri=True)
        return self._local.db

    def at(self, lat: float, lon: float) -> dict | None:
        x, y = lon * SCALE, lat * SCALE
        hit: dict = {}
        for lv, *row, shape in self._db().execute(self.SQL, (lon, lon, lat, lat)):
            if lv not in hit and inside(decode(shape), x, y):
                hit[lv] = row
        exact = COUNTY in hit
        if not exact:
            dy = NEAR_KM / 111.32
            dx = dy / max(0.1, math.cos(math.radians(lat)))
            near = []
            for lv, *row, shape in self._db().execute(self.SQL + " AND a.level = 1", (lon + dx, lon - dx, lat + dy, lat - dy)):
                near.append((edge_km(decode(shape), x, y), row))
            near = [n for n in near if n[0] <= NEAR_KM]
            if not near:
                return None
            hit = {COUNTY: min(near, key=lambda n: n[0])[1]}
        cname, cfull, state, _, _ = hit[COUNTY]
        tw, pl = hit.get(TOWNSHIP), hit.get(PLACE)
        inc = bool(pl) and pl[4] != CDP
        governs = tw[0] if tw and tw[1].split()[-1] in GOVERNS and state not in NO_TOWNSHIP_GOV else None
        return {"state": state, "county": cfull, "county_name": cname, "township": governs, "place": pl[0] if pl else None,
                "incorporated": inc, "town": pl[0] if inc else governs, "exact": exact}

    def named(self, names, near=None, near_km: float = 0.0) -> list:
        """[(box, rings)] of the places and townships called one of `names`; with `near`, those whose box comes within
        near_km of it. For contains(): which of many points lie in a town, without looking each point up."""
        keys = {key(n) for n in names} - {""}
        # the engine's town keys have lost their spaces: "stclair" is St. Clair ("saintrasburg" for Strasburg finds nothing)
        keys = sorted(keys | {full + k[2:] for k in keys for ab, full in (("st", "saint"), ("mt", "mount"), ("ft", "fort")) if k.startswith(ab)})
        if not keys:
            return []
        out = []
        for x0, x1, y0, y1, shape in self._db().execute(
                "SELECT b.x0, b.x1, b.y0, b.y1, a.shape FROM area a JOIN box b ON b.id = a.id "
                f"WHERE a.key IN ({','.join('?' * len(keys))})", keys):
            if near is not None:
                lat, lon = near
                dx = max(x0 - lon, 0.0, lon - x1) * math.cos(math.radians(lat))
                dy = max(y0 - lat, 0.0, lat - y1)
                if 111.32 * math.hypot(dx, dy) > near_km:
                    continue
            out.append(((x0, x1, y0, y1), decode(shape)))
        return out


def contains(areas, lat: float, lon: float) -> bool:
    return any(x0 <= lon <= x1 and y0 <= lat <= y1 and inside(r, lon * SCALE, lat * SCALE) for (x0, x1, y0, y1), r in areas)
