"""Earthquakes of the past seven days, magnitude 2.5 and up, kept in the news file.

Source: the U.S. Geological Survey's summary feed (GeoJSON). Public domain; USGS asks for the credit "U.S. Geological Survey"
(docs/legal/SEARCH-DATA-SOURCES.md). The whole feed is one file of about 40 KB (gzip), asked for every EVERY_S seconds from the
news poller's loop (step(), like recalls.py), never because of a search. Each answer replaces the table, so an event USGS
corrects or withdraws is corrected or gone here too. A failure doubles the wait up to MAX_WAIT_S, and Retry-After is honoured
when it asks for longer. NEWS_QUAKES=0 turns it off. SQLite only (NEWS_SQLITE).
"""
from __future__ import annotations

import datetime as dt
import gzip
import json
import math
import os
import re
import time
import urllib.error
import urllib.request

import newsdb
from recalls import _retry_after

URL = "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/2.5_week.geojson"
EVERY_S = 300
MAX_WAIT_S = 3600
TIMEOUT_S = 30
MAX_BYTES = 20 * 1024 * 1024
ENABLED = os.environ.get("NEWS_QUAKES", "1") != "0"
USER_AGENT = os.environ.get("NEWS_USER_AGENT") or "logout-news/1 (earthquake list for a home search box, every 5 minutes; contact +https://logout.cloud)"
SCHEMA = """
CREATE TABLE IF NOT EXISTS quakes (id TEXT PRIMARY KEY, at REAL NOT NULL, mag REAL NOT NULL, place TEXT NOT NULL, lat REAL NOT NULL,
    lon REAL NOT NULL, depth_km REAL, felt INTEGER, alert TEXT NOT NULL, reviewed INTEGER NOT NULL, url TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS quakes_state (key TEXT PRIMARY KEY, value REAL NOT NULL);
"""
_fails = 0


def log(msg: str) -> None:
    print(f"[quakes] {dt.datetime.now(dt.timezone.utc):%Y-%m-%dT%H:%M:%SZ} {msg}", flush=True)


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def parse(body: bytes) -> list[tuple]:
    """The feed -> rows. Explosions, quarry blasts and events without a place, size, time or USGS address are left out.
    Anything that is not the feed raises ValueError, so the caller keeps what it has. A quiet week may be empty."""
    data = json.loads(body)
    if not isinstance(data, dict) or data.get("type") != "FeatureCollection" or not isinstance(data.get("features"), list):
        raise ValueError("not the earthquake feed")
    out = []
    for f in data["features"]:
        p = f.get("properties") if isinstance(f, dict) else None
        xy = (f.get("geometry") or {}).get("coordinates") if p else None
        if not isinstance(p, dict) or p.get("type") != "earthquake" or not isinstance(xy, list) or len(xy) < 2:
            continue
        mag, at, lon, lat = _num(p.get("mag")), _num(p.get("time")), _num(xy[0]), _num(xy[1])
        place, url = " ".join(str(p.get("place") or "").split())[:160], str(p.get("url") or "")
        if None in (mag, at, lon, lat) or not place or not re.fullmatch(r"https://earthquake\.usgs\.gov/earthquakes/eventpage/\w{3,40}", url):
            continue
        felt = p.get("felt") if type(p.get("felt")) is int and p["felt"] > 0 else None
        out.append((str(f.get("id"))[:40], at / 1000, mag, place, lat, lon, _num(xy[2]) if len(xy) > 2 else None, felt, p["alert"] if p.get("alert") in ("green", "yellow", "orange", "red") else "", int(p.get("status") == "reviewed"), url))
    if data["features"] and not out:
        raise ValueError(f"{len(data['features'])} events, none of the known shape")
    return out


def store(conn, rows: list[tuple], now: float) -> None:
    with conn.transaction():
        conn.execute("DELETE FROM quakes")
        conn.executemany("INSERT OR REPLACE INTO quakes (id, at, mag, place, lat, lon, depth_km, felt, alert, reviewed, url) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)", rows)
        conn.execute("INSERT OR REPLACE INTO quakes_state (key, value) VALUES ('fetched', %s)", (now,))


def fetch() -> bytes:
    req = urllib.request.Request(URL, headers={"User-Agent": USER_AGENT, "Accept": "application/json", "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
        stream = gzip.GzipFile(fileobj=r) if r.headers.get("Content-Encoding") == "gzip" else r
        body = stream.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError("response too large")
    return body


def step(due: float | None, now: float | None = None, fetcher=None) -> float:
    """One look from the poller's loop: at most one request, then the time of the next look. due None (the first call)
    reads the last request from the table, so a restart does not ask again. Never raises."""
    global _fails
    now = time.time() if now is None else now
    if not ENABLED or not newsdb.is_sqlite():
        return math.inf
    if due is not None and now < due:
        return due
    try:
        if due is None:
            with newsdb.connect() as conn:
                conn.executescript(SCHEMA)
                last = conn.execute("SELECT value FROM quakes_state WHERE key = 'fetched'").fetchall()
            if last and now < last[0][0] + EVERY_S:
                return last[0][0] + EVERY_S
        rows = parse((fetcher or fetch)())
        with newsdb.connect() as conn:
            store(conn, rows, now)
        if due is None or _fails:                       # every 5 minutes is too often to write down each time
            log(f"{len(rows)} earthquakes in the past week")
        _fails = 0
        return now + EVERY_S
    except (urllib.error.URLError, TimeoutError, OSError, EOFError, ValueError, TypeError, newsdb.sqlite3.Error) as e:
        _fails += 1
        wait = max(min(EVERY_S * 2 ** _fails, MAX_WAIT_S), _retry_after(e, now))
        log(f"failed ({type(e).__name__}: {str(e)[:120]}), next try in {wait / 60:.0f} min")
        return now + wait
