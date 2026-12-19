"""One shape for small cards of public facts (earthquakes, and those that follow), so a new one needs no new page code.

    {"kind", "title", "rows": [{"lead", "text", "sub", "at", "url"}], "note", "source", "url", "checked"}

lead   a short figure before the row (a magnitude, an amount); may be ""
at     a time in UTC ("2026-12-14T06:51:33Z") the page shows as "2 hours ago" with the date; may be ""
url    https and on the kind's own HOSTS, or the row is plain text
note   what the card does not cover; shown beside the source
The public gateway and the start page check the same shape again before anything is drawn. Text only, never markup.
"""
from __future__ import annotations

import datetime as dt

ROWS = 8
HOSTS = {"quakes": "earthquake.usgs.gov", "nutrition": "fdc.nal.usda.gov", "works": "en.wikipedia.org", "meds": "dailymed.nlm.nih.gov"}


def stamp(t: float) -> str:
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def row(text: str, lead: str = "", sub: str = "", at: float | None = None, url: str = "") -> dict:
    return {"lead": lead, "text": text, "sub": sub, "at": stamp(at) if at is not None else "", "url": url}


def card(kind: str, title: str, rows: list[dict], source: str, url: str, note: str = "", checked: float | None = None) -> dict:
    assert kind in HOSTS
    return {"kind": kind, "title": title, "rows": rows[:ROWS], "note": note, "source": source, "url": url, "checked": stamp(checked) if checked is not None else ""}
