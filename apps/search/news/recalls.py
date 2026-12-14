"""Product recall notices of the US Consumer Product Safety Commission, kept in the news file.

Source: https://www.saferproducts.gov/RestWebServices/Recall (CPSC's public recall service, JSON). Terms, read 2026-12-14
(docs/legal/SEARCH-DATA-SOURCES.md): notices may be freely copied and distributed; CPSC is credited, no endorsement implied.
It covers household and consumer products. Food, medicine and road vehicles belong to other agencies and are not here.

How it is fetched, from the news poller's loop (step(), like fx.py):
  - the first time: one request a year of notices, newest first, FILL_EVERY_S apart (about 20 requests in 40 minutes)
  - after that: one request a day, only for notices published or changed since the last good one (OVERLAP_D days over)
  - every REFILL_D days the years are read again, one at a time, so a notice CPSC withdrew goes away here too
  - a failure doubles the wait up to a day, and Retry-After is honoured when it asks for longer
A search never causes a request. NEWS_RECALLS=0 turns it off. SQLite only (NEWS_SQLITE). Pictures are not fetched.
"""
from __future__ import annotations

import datetime as dt
import email.utils
import gzip
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import newsdb

URL = "https://www.saferproducts.gov/RestWebServices/Recall"
EVERY_S = 86400
FILL_EVERY_S = 120
RETRY_S = 1800
REFILL_D = 90
OVERLAP_D = 3
FIRST_YEAR = 2006
TIMEOUT_S = 60
MAX_BYTES = 40 * 1024 * 1024
ENABLED = os.environ.get("NEWS_RECALLS", "1") != "0"
USER_AGENT = os.environ.get("NEWS_USER_AGENT") or \
    "logout-news/1 (daily CPSC recall notices for a home search box; contact +https://logout.cloud)"
SCHEMA = """
CREATE TABLE IF NOT EXISTS recalls (id INTEGER PRIMARY KEY, date TEXT NOT NULL, title TEXT NOT NULL, product TEXT NOT NULL,
    hazard TEXT NOT NULL, remedy TEXT NOT NULL, units TEXT NOT NULL, url TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS recalls_date ON recalls (date DESC);
CREATE VIRTUAL TABLE IF NOT EXISTS recalls_fts USING fts5(title, product, company, tokenize='porter unicode61 remove_diacritics 2');
CREATE TABLE IF NOT EXISTS recalls_state (key TEXT PRIMARY KEY, value REAL NOT NULL);
"""
_fails = 0


def log(msg: str) -> None:
    print(f"[recalls] {dt.datetime.now(dt.timezone.utc):%Y-%m-%dT%H:%M:%SZ} {msg}", flush=True)


def _text(v, top: int) -> str:
    """One line of text, at most `top` characters, cut at a word."""
    t = " ".join(str(v or "").split())
    return t if len(t) <= top else t[:top].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"


# "...; Sold on Amazon by X": the shop is in many titles, and a search for "amazon recall" is not for all of them
_SOLD = re.compile(r"[;,]?\s+(?:and )?(?:(?:exclusively|only) )?sold (?:exclusively |only )?(?:on|at|by|through|via|in)\b[^;]*", re.I)


def _names(r: dict, key: str) -> list[str]:
    return [" ".join(str(x.get("Name") or "").split()) for x in r.get(key) or [] if isinstance(x, dict) and x.get("Name")]


def parse(body: bytes) -> list[dict]:
    """The service's JSON -> rows. A notice without a number, a date, a title or a cpsc.gov address is left out.
    Anything that is not a list of notices raises ValueError, so the caller keeps what it has."""
    data = json.loads(body)
    if not isinstance(data, list):
        raise ValueError("not a list of notices")
    out = []
    for r in data:
        if not isinstance(r, dict):
            raise ValueError("a notice is not an object")
        date, title = str(r.get("RecallDate") or "")[:10], _text(r.get("Title"), 300)
        url = str(r.get("URL") or "").strip().replace("http://", "https://", 1)
        if not isinstance(r.get("RecallID"), int) or not re.fullmatch(r"\d{4}-\d\d-\d\d", date) or not title \
                or not re.match(r"https://(www\.)?cpsc\.gov/[^\s<>\"']+$", url):
            continue
        products = [p for p in r.get("Products") or [] if isinstance(p, dict)]
        out.append({"id": r["RecallID"], "date": date, "title": title, "product": _text("; ".join(_names(r, "Products")), 300),
                    "hazard": _text(" ".join(_names(r, "Hazards")), 400), "remedy": _text(" ".join(_names(r, "Remedies")), 400),
                    "units": _text(next((p["NumberOfUnits"] for p in products if p.get("NumberOfUnits")), ""), 120), "url": url,
                    # who made or imported it; not the shops that sold it: "amazon recall" is not every product sold there
                    "company": _text("; ".join(_names(r, "Manufacturers") + _names(r, "Importers") + _names(r, "Distributors")
                                               + [str(p.get("Model") or "") for p in products]), 600)})
    if data and not out:
        raise ValueError(f"{len(data)} notices, none of the known shape")
    return out


def store(conn, rows: list[dict], state: dict, year: int | None = None) -> None:
    """Write the notices and the new state in one transaction. With `year`, the year's other notices are removed."""
    with conn.transaction():
        if year is not None and rows:
            conn.execute("DELETE FROM recalls_fts WHERE rowid IN (SELECT id FROM recalls WHERE date LIKE %s)", (f"{year}-%",))
            conn.execute("DELETE FROM recalls WHERE date LIKE %s", (f"{year}-%",))
        for r in rows:
            conn.execute("DELETE FROM recalls_fts WHERE rowid = %s", (r["id"],))
            conn.execute("INSERT OR REPLACE INTO recalls (id, date, title, product, hazard, remedy, units, url) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                         tuple(r[k] for k in ("id", "date", "title", "product", "hazard", "remedy", "units", "url")))
            conn.execute("INSERT INTO recalls_fts (rowid, title, product, company) VALUES (%s, %s, %s, %s)", (r["id"], _SOLD.sub(" ", r["title"]), r["product"], r["company"]))
        conn.executemany("INSERT OR REPLACE INTO recalls_state (key, value) VALUES (%s, %s)", list(state.items()))


def read_state(conn) -> dict:
    return dict(conn.execute("SELECT key, value FROM recalls_state").fetchall())


def plan(state: dict, now: float) -> tuple[dict, dict, int | None]:
    """What to ask next: (the request's parameters, the state after it succeeds, the year it replaces or None).
    state: next_year (the fill's next year, 0 = done), filled (when the last fill ended), fetched (the last good request)."""
    today = dt.datetime.fromtimestamp(now, dt.timezone.utc).date()
    year = int(state.get("next_year", today.year))
    if not year and now - state.get("filled", 0) > REFILL_D * 86400:
        year = today.year
    if year:
        done = year <= FIRST_YEAR
        after = {"next_year": 0 if done else year - 1, "fetched": now} | ({"filled": now} if done else {})
        return {"RecallDateStart": f"{year}-01-01", "RecallDateEnd": f"{year}-12-31"}, after, year
    since = dt.datetime.fromtimestamp(state.get("fetched", 0), dt.timezone.utc).date() - dt.timedelta(days=OVERLAP_D)
    return {"LastPublishDateStart": since.isoformat()}, {"fetched": now}, None


def fetch(params: dict) -> bytes:
    req = urllib.request.Request(URL + "?" + urllib.parse.urlencode({"format": "json", **params}),
                                 headers={"User-Agent": USER_AGENT, "Accept": "application/json", "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
        stream = gzip.GzipFile(fileobj=r) if r.headers.get("Content-Encoding") == "gzip" else r
        body = stream.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError("response too large")
    return body


def _retry_after(e, now: float) -> float:
    v = (getattr(e, "headers", None) or {}).get("Retry-After") or ""
    if v.strip().isdigit():
        return float(v)
    try:
        return max(0.0, email.utils.parsedate_to_datetime(v).timestamp() - now)
    except (TypeError, ValueError):
        return 0.0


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
        with newsdb.connect() as conn:
            conn.executescript(SCHEMA)
            state = read_state(conn)
        if due is None and state:
            due = state.get("fetched", 0) + (FILL_EVERY_S if state.get("next_year") else EVERY_S)
            if now < due:
                return due
        params, after, year = plan(state, now)
        rows = parse((fetcher or fetch)(params))
        with newsdb.connect() as conn:
            store(conn, rows, after, year)
        _fails = 0
        log(f"{len(rows)} notices ({'of ' + str(year) if year else 'since ' + params['LastPublishDateStart']})")
        return now + (FILL_EVERY_S if after.get("next_year") else EVERY_S)
    except (urllib.error.URLError, TimeoutError, OSError, EOFError, ValueError, newsdb.sqlite3.Error) as e:
        _fails += 1
        wait = max(min(RETRY_S * 2 ** (_fails - 1), EVERY_S), _retry_after(e, now))
        log(f"failed ({type(e).__name__}: {str(e)[:120]}), next try in {wait / 60:.0f} min")
        return now + wait
