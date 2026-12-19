"""Search operators: site:nj.gov permits, jaguar -car, "exact phrase".

    minus holds words, phrases ("land rover") and sites ("site:reddit.com", typed as -site:reddit.com)
    parse(q) -> Asked(words, site, minus, phrases) or None (no operator: an ordinary search)
    site_rows(web, lk, asked, k) -> rows of that site, for site:
    keep(rows, asked) -> (rows with the operators applied, whether every quoted phrase was seen)

A search with an operator takes its own route through the engine: it is never answered from a stored answer of the plain words,
and its answer is never stored. What the index can and cannot do (release rc16: word counts, no positions):
  * site: limits the retrieval itself to the host and its subdomains. Every word must be in the page. The index holds many pages of
    government and Stack Exchange sites and few or none of most others; the page then offers that site's own search.
  * -word leaves out a result whose title, address or description has the word (its plural and possessive too).
  * "a phrase": every word of it is searched for, and the results that show it as written come first. Page text holds no word order,
    so a result that only may contain it is marked as such by the caller, never passed off as exact.
"""
from __future__ import annotations

import re
from typing import NamedTuple
from urllib.parse import urlsplit

MANY_HOSTS = 2000              # a whole ending (site:.gov) has thousands: the address is then checked row by row, not in SQL
HITS = 20000                   # text hits looked at for one site: every word must match, so this is rarely reached
CHUNK = 500


class Asked(NamedTuple):
    words: str
    site: str
    minus: tuple
    phrases: tuple


_SITE = re.compile(r"(?:(?<=\s)|^)site:\s?(?:https?://)?(?:www\.)?([a-z0-9.-]+)(?:/\S*)?(?=\s|$)", re.I)
_HOST = re.compile(r"(?=.{3,100}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}")
_TLD = re.compile(r"gov|edu|mil|org|[a-z]{2}")                       # site:.gov; not .com, which is most of the web
_MINUS = re.compile(r"(?<=\s)-([^\W\d_][\w'-]{1,40})(?=\s|$)")
_NOT_SITE = re.compile(r"(?<=\s)-site:\s?(?:https?://)?(?:www\.)?([a-z0-9.-]+)(?:/\S*)?(?=\s|$)", re.I)
_NOT_QUOTED = re.compile(r"(?<=\s)-[\"“”]([^\"“”]{2,120})[\"“”]")
_QUOTED = re.compile(r"[\"“”]([^\"“”]{3,120})[\"“”]")


def _clean(s: str) -> str:
    return " ".join(w for w in (x.strip(".'-") for x in re.findall(r"[\w'&.+-]+", s.lower().replace("’", "'"))) if w)


# A site said as a word (search audit 2026-12-18): "wikipedia berlin" listed Berlin, Russia first and no Berlin, because
# "wikipedia" was searched as a word of the title. Only sites whose pages the index holds are read this way (Wikipedia,
# Wikivoyage, Wikibooks); "eagles reddit" stays an ordinary search, which already offers reddit.com.
SITE_WORDS = {"wikipedia": "en.wikipedia.org", "wikivoyage": "en.wikivoyage.org", "wikibooks": "en.wikibooks.org"}
_SITE_WORD = re.compile(r"^(?:(?P<a>wikipedia|wikivoyage|wikibooks)(?: (?:article|page|entry))?(?: (?:on|for|about))? (?P<x>.+)"
                        r"|(?P<y>.+?) (?:on |in )?(?P<b>wikipedia|wikivoyage|wikibooks)(?: (?:article|page|entry))?)$")
# about the site, not a search on it: "wikipedia donate", "wikipedia app"
_ABOUT_SITE = frozenset("app apps donate donation donations login log sign account edit editor editing foundation founder "
                        "founders logo search page article articles home homepage main ceo owner owned wiki".split())


def site_word(q: str) -> str | None:
    """"wikipedia berlin" / "berlin wikipedia" -> "site:en.wikipedia.org berlin"; None for anything else."""
    t = " ".join((q or "").lower().split())
    m = _SITE_WORD.match(t) if len(t) <= 120 and ":" not in t else None
    if not m:
        return None
    rest = (m["x"] or m["y"]).strip()
    if not rest or set(rest.split()) <= _ABOUT_SITE or any(w in SITE_WORDS for w in rest.split()):
        return None
    return f"site:{SITE_WORDS[m['a'] or m['b']]} {rest}"


def parse(q: str) -> Asked | None:
    if not q or len(q) > 200:
        return None
    rest, site, minus = " " + q, "", []
    for m in _NOT_SITE.finditer(rest):
        host = m[1].lower().strip(".")
        if _HOST.fullmatch(host) or _TLD.fullmatch(host):
            minus.append("site:" + host)
    if minus:
        rest = _NOT_SITE.sub(" ", rest)
    minus += [p for p in map(_clean, _NOT_QUOTED.findall(rest)) if p]
    rest = _NOT_QUOTED.sub(" ", rest)
    m = _SITE.search(rest)
    if m:
        host = m[1].lower().strip(".")
        if not _HOST.fullmatch(host) and not _TLD.fullmatch(host):
            return None
        site, rest = host, (rest[:m.start()] + " " + rest[m.end():])
    phrases = []
    for p in _QUOTED.findall(rest):
        p = _clean(p)
        if " " in p:                                    # one quoted word is just that word
            phrases.append(p)
    rest = re.sub(r"[\"“”]", " ", rest)
    minus += [w.lower() for w in _MINUS.findall(rest)]
    rest = _MINUS.sub(" ", rest)
    words = " ".join(rest.split())
    if minus and not words and not site:                # "-car" alone asks for nothing
        return None
    if not (site or minus or phrases):
        return None
    return Asked(words, site, tuple(dict.fromkeys(minus))[:8], tuple(dict.fromkeys(phrases))[:4])


def on_site(host: str, site: str) -> bool:
    host = (host or "").lower().removeprefix("www.")
    return host == site or host.endswith("." + site)


def _forms(w: str) -> re.Pattern:
    stem = re.escape(w.removesuffix("'s"))
    return re.compile(rf"(?<![^\W_]){stem}(?:e?s|'s)?(?![^\W_])", re.I)


def _text(r: dict) -> str:
    return " ".join(str(r.get(k) or "") for k in ("title", "content"))


def shows(r: dict, phrases) -> bool:
    """The row's title or description has every phrase, word for word."""
    t = f" {_clean(_text(r))} "
    return all(f" {p} " in t for p in phrases)


def keep(rows: list[dict], asked: Asked) -> tuple[list[dict], bool]:
    """The rows without a -word, those showing every quoted phrase first; True when at least one does (or none was asked)."""
    sites = [w[5:] for w in asked.minus if w.startswith("site:")]
    out = [_forms(w) for w in asked.minus if not w.startswith("site:")]
    rows = [r for r in rows if not any(on_site(urlsplit(r.get("url") or "").hostname or "", s) for s in sites)]
    rows = [r for r in rows if not any(p.search(_text(r)) or p.search(re.sub(r"[/_.?=&%+-]", " ", r.get("url") or "")) for p in out)]
    if not asked.phrases:
        return rows, True
    shown = [r for r in rows if shows(r, asked.phrases)]
    return shown + [r for r in rows if r not in shown], bool(shown)


def host_ids(db, site: str) -> list[int]:
    """The registry's ids of the site's hosts. `hosts` is a small table (about 55,000 rows), read once per search."""
    return [i for i, origin in db.execute("SELECT id, origin FROM r.hosts WHERE origin LIKE ?", (f"%{site}",))
            if on_site(urlsplit(origin).hostname or "", site)]


def site_rows(web, lk, asked: Asked, k: int) -> list[dict]:
    """Pages of asked.site whose text has every word, best first. No words: nothing, the caller finds the front page."""
    ids = host_ids(lk.db, asked.site)
    if not ids:
        return []
    only = f" AND r.host_id IN ({','.join(map(str, ids))})" if len(ids) <= MANY_HOSTS else ""
    q = " ".join([asked.words, *(() if asked.words else asked.phrases)])
    out, seen = [], set()

    def add(d: int, origin: str, path: str, title: str | None, alt: str | None) -> None:
        url = alt or (origin or "") + (path or "")
        key = url.split("://")[-1].removeprefix("www.").rstrip("/")
        if url.startswith(("http://", "https://")) and on_site(urlsplit(url).hostname or "", asked.site) and key not in seen:
            seen.add(key)
            out.append({"url": url, "title": title or url, "content": "", "source": "site"})

    sql = "SELECT r.doc_id, h.origin, r.path, r.title, r.alt FROM r.registry r JOIN r.hosts h ON h.id = r.host_id WHERE r.doc_id IN ({}){}"
    for kind in ("sites", "pages"):
        terms = web.terms(q, kind)
        if not terms:
            continue
        ix, tv = web.ix[kind], web.tv
        hits = ix.searcher.search(tv.Query.boolean_query([(tv.Occur.Must, tv.Query.term_query(ix.schema, "body", t)) for t in terms]), HITS).hits
        docs = [int(d) for d in ix.searcher.fast_field_values("doc_id", [a for _s, a in hits])] if hits else []
        for n in range(0, len(docs), CHUNK):
            part = docs[n:n + CHUNK]
            found = {r[0]: r for r in lk.db.execute(sql.format(",".join(map(str, part)), only))}
            for d in part:
                if d in found:
                    add(*found[d])
            if len(out) >= k * 3:
                break
    return out


def run(asked: Asked, web, lk, search, clean, k: int) -> dict:
    """{"results", "operators"}: the list for a search with operators. search(words, k, correct) is the engine's ordinary search and
    clean(rows) its filter for unwanted sites; both are given so this file needs no other."""
    rows: list[dict] = []
    if asked.site:
        rows = site_rows(web, lk, asked, k) if web is not None and (asked.words or asked.phrases) else []
        have = {_page(r["url"]) for r in rows}
        # what the ordinary search finds there too: Wikipedia articles, and the front page when only the site was typed
        rows += [r for r in search(asked.words or asked.site, k, False) if on_site(urlsplit(r.get("url") or "").hostname or "", asked.site) and _page(r["url"]) not in have]
    elif asked.words:
        rows = search(asked.words, k, not asked.phrases)
    rows, _ = keep(clean(rows), asked)
    exact = sum(1 for r in rows if shows(r, asked.phrases)) if asked.phrases else 0
    rows = [{n: v for n, v in r.items() if n != "corrected"} if asked.phrases else r for r in rows]
    return {"results": rows[:k], "operators": {"site": asked.site, "minus": list(asked.minus), "phrases": list(asked.phrases), "words": asked.words, "exact": min(exact, k)}}


def _page(url: str) -> str:
    return (url or "").split("://")[-1].removeprefix("www.").rstrip("/")
