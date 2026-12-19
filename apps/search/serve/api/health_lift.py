"""A health question gets a public-health page near the top (search audit 2026-12-18).

"covid vaccine side effects" led with sputnikvaccine.com and "flu symptoms" listed theraflu.com second, while MedlinePlus's
"COVID-19 Vaccines" and CDC's flu pages were in the index and never fetched: the ordinary search scores a site's name, and
a maker's front page named like the question beats a page about it.

    asks(q) -> the words naming what is asked about ("covid vaccine"), or None when q is no health question
    lift(q, rows, fetch) -> rows with one MedlinePlus or CDC page placed near the top, or rows unchanged

The pages are the titles of the MedlinePlus and CDC pages the release holds (a few thousand rows, read once by the engine
in the background: the registry has no index by site, so a search-time lookup took 3-5 s). A page is only taken when its
title has every word asked about, so a near page ("Sore Throat" for "strep throat") is never passed off as
the answer. Applied when the answer goes out, to a stored list too, and never stored. SEARCH_HEALTH_LIFT=0 turns it off.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

SOURCES = ("medlineplus.gov", "cdc.gov")
# Pages already as good as these: a list with one in its first three is left as it is
AUTHORITY = ("medlineplus.gov", "cdc.gov", "nih.gov", "fda.gov", "who.int", "nhs.uk", "mayoclinic.org", "clevelandclinic.org")

# Words that say what about a health matter is asked; each is dropped from the words looked for in a title ("vaccine" stays:
# "covid vaccine" wants the vaccines page, not the disease).
ASK_WORDS = frozenset("""symptom symptoms sign signs side effect effects treatment treatments treat treating cure cures
causes cause causing dosage dose doses overdose contagious diagnosis diagnosed
incubation prevention prevent recovery remedy remedies medication medications interactions risk risks complications""".split())
# A question names a symptom or condition word only with one of these (a bare "flu" or "migraine" is an ordinary search)
# ("causes" is not one: "what causes the seasons")
TRIGGERS = frozenset("""symptom symptoms side treatment treatments cure vaccine vaccines vaccination dosage dose
overdose contagious diagnosis incubation remedies remedy medication interactions complications""".split())
_STOP = frozenset("""a an the of for to in on at and or is are was be can do does how what when why which who long
my your i you it its with without during after before from by vs about should get getting""".split())
_WORD = re.compile(r"[a-z0-9]+")
_NOT_HEALTH = re.compile(r"\b(?:car|cars|truck|engine|game|games|movie|film|album|song|lyrics|stock|stocks|"
                         r"windows|iphone|android|software|plant|plants|tree|trees|dog|dogs|cat|cats|horse)\b")


def _host(url: str) -> str:
    return (urlsplit(url or "").hostname or "").lower().removeprefix("www.")


def on(host: str, site: str) -> bool:
    return host == site or host.endswith("." + site)


def asks(q: str) -> str | None:
    t = (q or "").lower()
    words = _WORD.findall(t)
    if not words or len(words) > 10 or TRIGGERS.isdisjoint(words) or _NOT_HEALTH.search(t) or ":" in t:
        return None
    core = [w for w in words if w not in ASK_WORDS and w not in _STOP and not w.isdigit()]
    return " ".join(core) if core and len(core) <= 4 else None


def _stem(w: str) -> str:
    return w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith("ss") else w


def titled(title: str, core: str) -> bool:
    """Every word asked about is a word of the title, a plural "s" aside ("covid vaccine" in "COVID-19 Vaccines"). Never a
    longer word that starts with it: "season" is not "Seasonal Affective Disorder"."""
    tw = {_stem(w) for w in _WORD.findall((title or "").lower())}
    return all(_stem(w) in tw for w in core.split())


def _front(url: str) -> bool:
    return urlsplit(url or "").path in ("", "/")


def _first(title: str) -> str:
    """The page's own name: "Flu | Flu Symptoms | Stomach Flu" -> "Flu"; "Metformin: MedlinePlus Drug Information" -> "Metformin"."""
    return re.split(r"\s[|:–-]\s|:\s", title or "", maxsplit=1)[0]


def pick(core: str, pages: list[tuple[str, str, str]]) -> tuple[str, str] | None:
    """(url, title) of the page whose own name is closest to what is asked, from (site, url, title) rows: every word asked
    about in it, then the fewest other words, then MedlinePlus before CDC, then the site's own pages before its magazine."""
    want = {_stem(w) for w in core.split()}
    best = None
    for site, url, title in pages:
        if not titled(title, core):
            continue
        name = {_stem(w) for w in _WORD.findall(_first(title).lower())}
        named = want <= name
        key = (not named, len(name - want) if named else len({_stem(w) for w in _WORD.findall(title.lower())} - want),
               SOURCES.index(site) if site in SOURCES else 9, _host(url) != site, len(url))
        if best is None or key < best[0]:
            best = (key, url, title)
    return (best[1], best[2]) if best else None


def lift(q: str, rows: list[dict], pages) -> list[dict]:
    """pages: the (site, url, title) rows of SOURCES (the engine reads them once), or None while they are not read yet."""
    core = asks(q)
    if not core or not rows or not pages:
        return rows
    if any(on(_host(r.get("url")), a) for r in rows[:3] for a in AUTHORITY):
        return rows
    got = pick(core, pages)
    if got is None:
        return rows
    url, title = got
    have = {(r.get("url") or "").split("://")[-1].removeprefix("www.").rstrip("/") for r in rows}
    if url.split("://")[-1].removeprefix("www.").rstrip("/") in have:
        return rows
    page = {"url": url, "title": _first(title) if len(_first(title)) >= 3 else title, "content": "", "source": "site", "health": True}
    at = 0 if _front(rows[0].get("url")) and not _host(rows[0].get("url")).endswith(".gov") else 1   # a maker's front page gives way
    return rows[:at] + [page] + rows[at:]
