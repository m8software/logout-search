#!/usr/bin/env python3
"""Draws the small map of the Nearby box as one SVG picture, from nearmap.sqlite (slim.py). Standard library only: the same
file runs behind the public site, on a Logout box and in the download.

  nearmap.py serve --db F [--host H] [--port 8095]     GET /map?p=lat,lon;lat,lon&w=600&h=230&t=light|dark   GET /healthz
  nearmap.py draw  --db F --points P [--w N --h N --theme T] > map.svg

Privacy: a request says which area somebody looks at. Nothing of it is logged, counted or kept on disk; pictures are kept in this
process's memory only. Whatever goes wrong is a 404 with no body, and the page shows the box without a map.
"""
import argparse, functools, html, math, re, sqlite3, sys, threading, zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

CREDIT = "© OpenMapTiles © OpenStreetMap contributors"
MAX_POINTS, TOP_ZOOM, FONT = 12, 15.0, "font-family='system-ui,-apple-system,Segoe UI,Roboto,Noto Sans,sans-serif'"
THEMES = {
    "light": dict(bg="#f8f4f0", water="#bfd9f2", green="#cfe5bd", wood="#d9e8cc", minor="#ffffff", minor_c="#d9d2ca", mid="#fff1b8", mid_c="#e3b878", big="#ffcc88",
                  big_c="#e9ac77", rail="#b9b4ae", border="#9e9cab", road_t="#765d3a", place_t="#333333", water_t="#5d8fc0", halo="#ffffff", pin="#0a0a0a", pin_t="#ffffff", credit="#555555"),
    "dark": dict(bg="#1b1b1b", water="#2f3440", green="#222a22", wood="#20261f", minor="#363636", minor_c="#1b1b1b", mid="#4a4a4a", mid_c="#1b1b1b", big="#5f5a50",
                 big_c="#1b1b1b", rail="#3b3b3b", border="#6a6a72", road_t="#a3a3a3", place_t="#d4d4d4", water_t="#7f8ca5", halo="#1b1b1b", pin="#ffffff", pin_t="#0a0a0a", credit="#a0a0a0"),
}
# class -> (colour, width in px at zoom 14, drawn from this zoom on, order)
ROADS = {"minor": ("minor", 4.2, 12.6, 1), "tertiary": ("minor", 5.4, 11.2, 2), "secondary": ("mid", 6.0, 10, 3), "primary": ("mid", 7.0, 8, 4),
         "trunk": ("big", 7.6, 8, 5), "motorway": ("big", 8.4, 8, 6)}


def varint(b, i):
    r = s = 0
    while True:
        c = b[i]; i += 1
        r |= (c & 127) << s
        if c < 128:
            return r, i
        s += 7


def fields(b):
    i, n = 0, len(b)
    while i < n:
        t, i = varint(b, i)
        w = t & 7
        if w == 0:
            v, i = varint(b, i)
        elif w == 2:
            ln, i = varint(b, i)
            v = b[i:i + ln]; i += ln
        else:
            ln = 8 if w == 1 else 4
            v = b[i:i + ln]; i += ln
        yield t >> 3, v


def packed(b):
    i, out = 0, []
    while i < len(b):
        v, i = varint(b, i); out.append(v)
    return out


def layers(tile):
    """{layer name: (extent, [(type, {key: text or int}, geometry)])}; a value that is no text and no integer is left out."""
    out = {}
    for f, raw in fields(tile):
        if f != 3:
            continue
        name, extent, keys, vals, feats = "", 4096, [], [], []
        for k, v in fields(raw):
            if k == 1: name = bytes(v).decode()
            elif k == 2: feats.append(v)
            elif k == 3: keys.append(bytes(v).decode())
            elif k == 4:
                val = None
                for vk, vv in fields(v):
                    val = bytes(vv).decode("utf-8", "replace") if vk == 1 else vv if vk in (4, 5, 7) else (vv >> 1) ^ -(vv & 1) if vk == 6 else None
                vals.append(val)
            elif k == 5: extent = v
        rows = []
        for ft in feats:
            typ, tags, geom = 0, [], b""
            for k, v in fields(ft):
                if k == 2: tags = packed(v)
                elif k == 3: typ = v
                elif k == 4: geom = v
            rows.append((typ, {keys[tags[j]]: vals[tags[j + 1]] for j in range(0, len(tags) - 1, 2)}, geom))
        out[name] = (extent, rows)
    return out


def paths(geom, ox, oy, k):
    """Tile geometry -> [[(x, y), ...]] in picture pixels"""
    g, i, x, y, out = packed(geom), 0, 0, 0, []
    while i < len(g):
        cmd, cnt = g[i] & 7, g[i] >> 3; i += 1
        if cmd == 7:
            if out: out[-1].append(out[-1][0])
            continue
        for _ in range(cnt):
            x += (g[i] >> 1) ^ -(g[i] & 1); y += (g[i + 1] >> 1) ^ -(g[i + 1] & 1); i += 2
            p = (ox + x * k, oy + y * k)
            if cmd == 1: out.append([p])
            else: out[-1].append(p)
    return out


def merc(lat, lon):
    s = math.sin(math.radians(max(-85.0, min(85.0, lat))))
    return (lon + 180) / 360, 0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)


def d_of(lines, close=False):
    out = []
    for ln in lines:
        seg, last = [], None
        for p in ln:
            if last is None or abs(p[0] - last[0]) + abs(p[1] - last[1]) >= 1.0 or p is ln[-1]:
                seg.append(f"{p[0]:.1f} {p[1]:.1f}".replace(".0 ", " ").removesuffix(".0")); last = p
        if len(seg) > 1:
            out.append("M" + "L".join(seg) + ("Z" if close else ""))
    return "".join(out)


def seen(lines, w, h, pad=12, small=0.0):
    """The lines that touch the picture; shapes under `small` pixels both ways are left out"""
    out = []
    for ln in lines:
        xs = [p[0] for p in ln]; ys = [p[1] for p in ln]
        if max(xs) >= -pad and min(xs) <= w + pad and max(ys) >= -pad and min(ys) <= h + pad and (max(xs) - min(xs) >= small or max(ys) - min(ys) >= small):
            out.append(ln)
    return out


def inside(lines, w, h):
    """The parts of the lines that are in the picture: a name is written on a piece that can be seen."""
    out = []
    for ln in lines:
        cur = []
        for (ax, ay), (bx, by) in zip(ln, ln[1:]):
            dx, dy, t0, t1 = bx - ax, by - ay, 0.0, 1.0
            for p, q in ((-dx, ax), (dx, w - ax), (-dy, ay), (dy, h - ay)):
                if p == 0:
                    if q < 0: t1 = -1.0
                elif p < 0: t0 = max(t0, q / p)
                else: t1 = min(t1, q / p)
            if t0 >= t1:
                if len(cur) > 1: out.append(cur)
                cur = []
                continue
            if not cur or t0 > 0:
                if len(cur) > 1: out.append(cur)
                cur = [(ax + dx * t0, ay + dy * t0)]
            cur.append((ax + dx * t1, ay + dy * t1))
            if t1 < 1:
                out.append(cur); cur = []
        if len(cur) > 1: out.append(cur)
    return out


class Maps:
    def __init__(self, path):
        self.db = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True, check_same_thread=False)
        self.lock = threading.Lock()
        meta = dict(self.db.execute("SELECT key, value FROM meta"))
        self.zmin, self.zmax = int(meta["minzoom"]), int(meta["maxzoom"])
        self.draw = functools.lru_cache(maxsize=256)(self._draw)          # about 40 KB each; never on disk

    def tile(self, z, x, y):
        with self.lock:
            r = self.db.execute("SELECT coalesce(t.data, s.data) FROM tiles t LEFT JOIN tiles s ON s.id = t.same WHERE t.id = ?", (z << 58 | x << 29 | y,)).fetchone()
        return layers(zlib.decompress(r[0])) if r else None

    def _draw(self, points, w, h, theme):
        """points: ((lat, lon), ...) in the list's order. -> SVG text, or None when the map does not reach there."""
        c = THEMES[theme]
        ms = [merc(*p) for p in points]
        x0, x1 = min(m[0] for m in ms), max(m[0] for m in ms); y0, y1 = min(m[1] for m in ms), max(m[1] for m in ms)
        top, bottom, side = 46, 28, 34                                    # a pin stands above its point; the credit line is below
        zoom = min(TOP_ZOOM, math.log2((w - 2 * side) / 512 / max(x1 - x0, 1e-9)), math.log2((h - top - bottom) / 512 / max(y1 - y0, 1e-9)))
        if zoom < self.zmin:
            return None
        world = 512 * 2 ** zoom
        left, up = (x0 + x1) / 2 * world - w / 2, (y0 + y1) / 2 * world - (top + (h - top - bottom) / 2)
        tz = max(self.zmin, min(self.zmax, int(zoom + .7))); size = world / 2 ** tz
        shapes = {"wood": [], "green": [], "water": [], "stream": [], "rail": [], "border": []}
        roads, names, places, found = {}, {}, [], 0
        for tx in range(int(left // size), int((left + w) // size) + 1):
            for ty in range(int(up // size), int((up + h) // size) + 1):
                t = self.tile(tz, tx, ty)
                if t is None:
                    continue
                found += 1
                ox, oy = tx * size - left, ty * size - up

                def each(layer):
                    ext, rows = t.get(layer, (4096, []))
                    for typ, a, g in rows:
                        yield typ, a, g, size / ext
                for _t, a, g, k in each("landcover") if zoom >= 11 else ():      # in a wide view it is the weight of the picture and no help
                    if a.get("class") in ("wood", "grass"):
                        shapes["wood" if a["class"] == "wood" else "green"] += seen(paths(g, ox, oy, k), w, h, small=4)
                for typ, _a, g, k in each("park"):
                    if typ == 3: shapes["green"] += seen(paths(g, ox, oy, k), w, h, small=4)
                for _t, _a, g, k in each("water"):
                    shapes["water"] += seen(paths(g, ox, oy, k), w, h, small=2)
                for _t, a, g, k in each("waterway"):
                    if a.get("class") in ("river", "canal"): shapes["stream"] += seen(paths(g, ox, oy, k), w, h)
                for typ, a, g, k in each("transportation"):
                    cls = a.get("class")
                    if typ == 2 and cls in ROADS and zoom >= ROADS[cls][2]:
                        roads.setdefault(cls, []).extend(seen(paths(g, ox, oy, k), w, h))
                    elif typ == 2 and cls == "rail" and not a.get("service") and zoom >= 11:
                        shapes["rail"] += seen(paths(g, ox, oy, k), w, h)
                for _t, a, g, k in each("boundary"):
                    if isinstance(a.get("admin_level"), int) and a["admin_level"] <= 4 and not a.get("maritime"):
                        shapes["border"] += seen(paths(g, ox, oy, k), w, h)
                for typ, a, g, k in each("transportation_name"):
                    if typ == 2 and a.get("class") in ROADS and (a.get("name") or a.get("ref")):
                        names.setdefault((a.get("name") or "", a.get("ref") or "", a["class"]), []).extend(inside(paths(g, ox, oy, k), w, h))
                for _t, a, g, k in each("place"):
                    if a.get("name") and a.get("class") in ("city", "town", "village", "suburb", "neighbourhood", "hamlet"):
                        for ln in paths(g, ox, oy, k): places.append((a["class"], a.get("rank") or 99, a.get("name:latin") or a["name"], ln[0]))
        if not found:
            return None
        o = [f"<svg xmlns='http://www.w3.org/2000/svg' width='{w}' height='{h}' viewBox='0 0 {w} {h}'><rect width='{w}' height='{h}' fill='{c['bg']}'/>"]

        def fill(key, col):
            if shapes[key]: o.append(f"<path fill='{col}' fill-rule='evenodd' d='{d_of(shapes[key], True)}'/>")

        def line(lines, col, width, extra=""):
            d = d_of(lines)
            if d: o.append(f"<path fill='none' stroke='{col}' stroke-width='{width:.1f}' stroke-linejoin='round' {extra} d='{d}'/>")
        fill("wood", c["wood"]); fill("green", c["green"]); fill("water", c["water"])
        line(shapes["stream"], c["water"], 2); line(shapes["rail"], c["rail"], 1.4)
        f = 1.45 ** (zoom - 14)
        order = sorted(roads, key=lambda r: ROADS[r][3])
        for r in order: line(roads[r], c[ROADS[r][0] + "_c"], max(1.0, ROADS[r][1] * f) + 1.6, "stroke-linecap='round'")
        for r in order: line(roads[r], c[ROADS[r][0]], max(0.8, ROADS[r][1] * f), "stroke-linecap='round'")
        line(shapes["border"], c["border"], 1.4, "stroke-dasharray='7 3 2 3'")
        # labels, the pins' own places first: nothing is written under a pin or over another label
        pins = [(m[0] * world - left, m[1] * world - up) for m in ms]
        taken = [(x - 16, y - 40, x + 16, y + 3) for x, y in pins] + [(w - 262, h - 17, w, h)]

        def free(x, y, bw, bh):
            box = (x - bw / 2, y - bh / 2, x + bw / 2, y + bh / 2)
            if box[0] < 3 or box[1] < 3 or box[2] > w - 3 or box[3] > h - 3 or any(box[0] < b[2] and box[2] > b[0] and box[1] < b[3] and box[3] > b[1] for b in taken):
                return False
            taken.append(box)
            return True
        sizes = {"city": 17, "town": 15, "village": 13, "suburb": 12, "neighbourhood": 11, "hamlet": 11}
        text = lambda x, y, s, fs, col, extra="": f"<text x='{x:.0f}' y='{y:.0f}' font-size='{fs}' fill='{col}' {extra}>{html.escape(s, quote=True)}</text>"  # noqa: E731
        lab, done = [], set()
        for cls, _rank, s, (x, y) in sorted(places, key=lambda p: (-sizes[p[0]], p[1])):
            if s in done: continue                                       # a tile repeats what lies just over its edge
            fs = sizes[cls]; bw = len(s) * fs * .56 + 8
            for dx, dy in ((0, 0), (0, 14), (bw / 2 + 18, -18), (-bw / 2 - 18, -18)):      # beside the pin when the name is under it
                if free(x + dx, y + dy, bw, fs + 6):
                    lab.append(text(x + dx, y + dy + fs * .35, s, fs, c["place_t"], "font-weight='600'")); done.add(s); break
        shields = 0
        for (s, ref, cls), lines in sorted(names.items(), key=lambda e: -ROADS[e[0][2]][3]):
            best = max(lines, key=lambda ln: sum(math.dist(a, b) for a, b in zip(ln, ln[1:])), default=None)
            if not best or len(best) < 2: continue
            run = sum(math.dist(a, b) for a, b in zip(best, best[1:]))
            mid, acc = None, 0.0
            for a, b in zip(best, best[1:]):
                seg = math.dist(a, b)
                if acc + seg >= run / 2 and seg:
                    q = (run / 2 - acc) / seg; mid = (a[0] + (b[0] - a[0]) * q, a[1] + (b[1] - a[1]) * q, math.degrees(math.atan2(b[1] - a[1], b[0] - a[0]))); break
                acc += seg
            if not mid: continue
            x, y, ang = mid
            if ref and ROADS[cls][3] >= 3 and shields < 6 and len(ref) <= 8 and ref not in done and run > 30:
                bw = len(ref) * 6.2 + 8
                if free(x, y, bw + 4, 18):
                    done.add(ref); shields += 1
                    lab.append(f"<rect x='{x - bw / 2:.0f}' y='{y - 7:.0f}' width='{bw:.0f}' height='14' rx='3' fill='{c['halo']}' stroke='{c['road_t']}' stroke-width='.8' style='paint-order:normal'/>"
                               + text(x, y + 3.7, ref, 10.5, c["place_t"], "font-weight='600'"))
                continue
            wid = len(s) * 6.1
            if s and s not in done and run > wid * 1.05:
                ang = ang - 180 if ang > 90 else ang + 180 if ang < -90 else ang
                r = math.radians(ang)
                if free(x, y, abs(wid * math.cos(r)) + 12 * abs(math.sin(r)) + 4, abs(wid * math.sin(r)) + 12 * abs(math.cos(r)) + 2):
                    done.add(s); lab.append(text(x, y + 3.6, s, 11, c["road_t"], f"transform='rotate({ang:.0f} {x:.0f} {y:.0f})'"))
        o.append(f"<g {FONT} text-anchor='middle' stroke='{c['halo']}' stroke-width='3' stroke-linejoin='round' style='paint-order:stroke'>" + "".join(lab) + "</g>")
        for i in sorted(range(len(pins)), key=lambda i: (pins[i][1], -i)):      # a pin further south stands in front
            x, y = pins[i]
            o.append(f"<g transform='translate({x - 14:.1f} {y - 35:.1f})'><path d='M14 35C14 35 2 22 2 13a12 12 0 0 1 24 0c0 9-12 22-12 22z' fill='{c['pin']}' stroke='{c['bg']}' stroke-width='2'/>"
                     f"<text x='14' y='17.6' {FONT} font-size='13' font-weight='700' text-anchor='middle' fill='{c['pin_t']}'>{i + 1}</text></g>")
        o.append(f"<rect x='{w - 258}' y='{h - 16}' width='258' height='16' fill='{c['bg']}' fill-opacity='.8'/><text x='{w - 5}' y='{h - 4.5}' {FONT} font-size='10.5' text-anchor='end' fill='{c['credit']}'>{CREDIT}</text></svg>")
        return "".join(o)


POINT = re.compile(r"-?\d{1,2}(?:\.\d{1,6})?,-?\d{1,3}(?:\.\d{1,6})?")


def parse(query):
    """-> (points, w, h, theme), or None: every value is checked here, nothing else reaches the drawing."""
    q = parse_qs(query)
    one = lambda k, d: (q.get(k) or [d])[0]  # noqa: E731
    parts = one("p", "").split(";")
    if not 1 <= len(parts) <= MAX_POINTS or not all(POINT.fullmatch(p) for p in parts):
        return None
    pts = tuple(tuple(round(float(v), 5) for v in p.split(",")) for p in parts)
    if any(abs(a) > 85 or abs(b) > 180 for a, b in pts) or not (one("w", "600").isdigit() and one("h", "230").isdigit()):
        return None
    w, h = int(one("w", "600")), int(one("h", "230"))
    if not (w <= 1200 and 120 <= h <= 600):
        return None
    w = min((340, 480, 700, 1000), key=lambda v: abs(v - w))            # a few widths only, so a picture is used again
    return pts, w, h, "dark" if one("t", "light") == "dark" else "light"


class Handler(BaseHTTPRequestHandler):
    maps = None
    protocol_version = "HTTP/1.1"
    timeout = 20

    def log_message(self, *a):                                           # never: a request names an area
        pass

    def reply(self, code, body=b"", ctype="text/plain"):
        self.send_response(code)
        if body: self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "private, max-age=3600" if code == 200 and "svg" in ctype else "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        u = urlsplit(self.path)
        if u.path == "/healthz":
            return self.reply(200, b"ok")
        svg = None
        if u.path == "/map":
            try:
                a = parse(u.query)
                svg = a and self.maps.draw(*a)
            except Exception as e:  # noqa: BLE001 - the box without a map; the kind of error only, never the request
                print(f"nearmap: {type(e).__name__}", file=sys.stderr, flush=True)
        return self.reply(200, svg.encode(), "image/svg+xml") if svg else self.reply(404)


def main():
    ap = argparse.ArgumentParser(); sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve"); s.add_argument("--db", required=True); s.add_argument("--host", default="127.0.0.1"); s.add_argument("--port", type=int, default=8095)
    d = sub.add_parser("draw"); d.add_argument("--db", required=True); d.add_argument("--points", required=True)
    d.add_argument("--w", default="700"); d.add_argument("--h", default="230"); d.add_argument("--theme", default="light")
    a = ap.parse_args()
    maps = Maps(a.db)
    if a.cmd == "draw":
        args = parse(f"p={a.points}&w={a.w}&h={a.h}&t={a.theme}")
        svg = args and maps.draw(*args)
        if not svg: sys.exit("no map there")
        return print(svg)
    Handler.maps = maps
    ThreadingHTTPServer.daemon_threads = True
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
