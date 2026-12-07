#!/usr/bin/env python3
"""article_facts.py: a person's height as the Wikipedia article states it.

The answer box credits "Wikipedia" and links the article, but its number is Wikidata's P2048, and the two disagree
for some people (Cam Skattebo: Wikidata 180 cm, the article's infobox 5 ft 9 in). The importer's wiki_docs.infobox
cannot carry the article's height: it is plain text (strip_code), which drops {{height|...}} and {{convert|...}}, the
forms most infoboxes use. So this reads the article's WIKITEXT.

    article_facts.py height_cm < wikitext         one article: the height in cm, or nothing
    article_facts.py extract DUMP OUT.tsv         every person article of an enwiki pages-articles dump:
                                                  title TAB P2048 TAB cm   (needs importer/wikiparse + mwparserfromhell)
    facts_build.py build ... --article-values OUT.tsv   reads that file into facts.sqlite's article_values table

Only a person's infobox counts (one with a birth field): a building's "height" is not a person's. A range, a value
outside 120..260 cm or an infobox that names two different heights is not read (None). Stdlib only for height_cm.
"""
from __future__ import annotations

import re
import sys

LO_CM, HI_CM = 120.0, 260.0
_FRAC = {"½": ".5", "¼": ".25", "¾": ".75", "⅓": ".33", "⅔": ".67"}
_NUM = r"(\d+(?:\.\d+)?)(?:\s*(½|¼|¾)|[\s+]+(\d+)\s*/\s*(\d+))?"
_FIELD = re.compile(r"\|\s*([a-z_]+?)\s*=\s*", re.I)
_BIRTH = re.compile(r"\|\s*(?:birth_date|birth_year|born|birth_place|birthdate|birth_name)\s*=\s*\S", re.I)
_COMMENT = re.compile(r"<!--.*?-->", re.S)
_REF = re.compile(r"<ref[^>/]*/>|<ref[^>]*>.*?</ref>", re.S | re.I)


def _num(m: re.Match, i: int = 1) -> float:
    """The number a _NUM match holds (groups i..i+3): 5, 9.5, "9½", "9 1/2"."""
    v = float(m.group(i))
    if m.group(i + 1):
        v += float(_FRAC[m.group(i + 1)])
    elif m.group(i + 2):
        v += int(m.group(i + 2)) / int(m.group(i + 3))
    return v


def _val(s: str) -> float | None:
    m = re.match(r"\s*" + _NUM + r"\s*$", s)
    return _num(m) if m else None


def _field(box: str, key: str) -> str | None:
    """The value of `| key = value` in the infobox text, to the next top-level `|` or the end: balanced {{ }} / [[ ]]."""
    for m in _FIELD.finditer(box):
        if m.group(1).lower() != key:
            continue
        depth, out = 0, []
        for ch in box[m.end():]:
            if ch in "{[":
                depth += 1
            elif ch in "}]":
                depth -= 1
                if depth < 0:
                    break
            elif ch == "|" and depth == 0:
                break
            elif ch == "\n" and depth == 0 and out and re.match(r"\s*\|", box[m.end() + len(out):]):
                break
            out.append(ch)
        v = "".join(out).strip()
        return v or None
    return None


def _template_cm(v: str) -> float | None:
    """{{height|ft=5|in=9}}, {{height|m=1.80}}, {{convert|1.80|m|ftin}}, {{convert|5|ft|9|in|cm}}, {{convert|175|cm}}."""
    m = re.match(r"\{\{\s*(height|convert|cvt)\s*\|(.*)\}\}\s*$", v, re.I | re.S)
    if not m:
        return None
    name, body = m.group(1).lower(), m.group(2)
    parts = [p.strip() for p in body.split("|")]
    if name == "height":
        kv = {k.strip().lower(): x.strip() for k, _, x in (p.partition("=") for p in parts) if _}
        cm = 0.0
        seen = False
        for k, mul in (("m", 100.0), ("cm", 1.0), ("ft", 30.48), ("in", 2.54)):
            if k in kv:
                x = _val(kv[k])
                if x is None:
                    return None
                cm += x * mul
                seen = True
        return cm if seen else None
    pos = [p for p in parts if "=" not in p]                           # convert: value, unit [, value, unit] [, out]
    if len(pos) >= 2:
        a, u = _val(pos[0]), pos[1].lower()
        if a is None:
            return None
        if u in ("m", "cm", "ft", "in"):
            cm = a * {"m": 100.0, "cm": 1.0, "ft": 30.48, "in": 2.54}[u]
            if u == "ft" and len(pos) >= 4 and pos[3].lower() in ("in", "inch", "inches"):
                b = _val(pos[2])
                if b is None:
                    return None
                cm += b * 2.54
            return cm
    return None


def _text_cm(v: str) -> float | None:
    """Plain text in the field: "5 ft 9 in", "5 ft 9½ in (1.77 m)", "1.80 m", "175 cm", "5'9\"" ."""
    v = re.sub(r"&nbsp;| ", " ", v)
    if re.search(r"\d\s*(?:ft|feet|in|inches|cm|m|'|\")?\s*(?:-|–|—|to)\s*\d", v):   # a range is not a height
        return None
    m = re.search(r"(\d+)\s*(?:ft|feet|foot|')\s*(?:(\d+(?:\.\d+)?)\s*(½|¼|¾)?\s*(?:in\b|inches|\"|′′|''))?", v)
    if m:
        cm = float(m.group(1)) * 30.48
        if m.group(2):
            cm += (float(m.group(2)) + (float(_FRAC[m.group(3)]) if m.group(3) else 0)) * 2.54
        return cm
    m = re.search(r"(\d+(?:\.\d+)?)\s*m\b", v)
    if m:
        return float(m.group(1)) * 100
    m = re.search(r"(\d+(?:\.\d+)?)\s*cm\b", v)
    return float(m.group(1)) if m else None


def infobox_text(wikitext: str) -> str | None:
    """The first {{Infobox ...}} of the article, balanced, or None."""
    m = re.search(r"\{\{\s*infobox", wikitext[:60000], re.I)
    if not m:
        return None
    s = wikitext[m.start():m.start() + 60000]
    depth, j = 0, 0
    while j < len(s) - 1:
        two = s[j:j + 2]
        if two == "{{":
            depth, j = depth + 1, j + 2
        elif two == "}}":
            depth, j = depth - 1, j + 2
            if depth == 0:
                return s[:j]
        else:
            j += 1
    return s


def height_cm(wikitext: str) -> float | None:
    """The person's height in cm as the article's infobox says it, or None (no infobox, not a person, no height, a
    range, out of 120..260 cm, or two fields that disagree by more than 2 cm)."""
    t = _REF.sub("", _COMMENT.sub("", wikitext))
    box = infobox_text(t)
    if not box or not _BIRTH.search(box):
        return None
    found: list[float] = []
    ft, inch = _field(box, "height_ft"), _field(box, "height_in")
    if ft is not None and _val(ft) is not None:
        found.append(_val(ft) * 30.48 + (_val(inch) or 0.0 if inch is not None else 0.0) * 2.54)
    for key, mul in (("height_m", 100.0), ("height_cm", 1.0)):
        v = _field(box, key)
        if v is not None and _val(v) is not None:
            found.append(_val(v) * mul)
    h = _field(box, "height")
    if h is not None:
        x = _template_cm(h)
        if x is None:
            x = _text_cm(h)
        if x is not None:
            found.append(x)
    found = [round(x, 1) for x in found if LO_CM <= x <= HI_CM]
    if not found or max(found) - min(found) > 2.0:
        return None
    return found[0]


def cmd_extract(dump: str, out: str) -> None:
    here = __file__.rsplit("/", 1)[0]
    sys.path.insert(0, here.rsplit("/", 1)[0] + "/importer")
    from wikiparse import _pages                                         # noqa: PLC0415 (needs mwparserfromhell)
    n = k = 0
    with open(out, "w", encoding="utf-8") as f:
        for kind, _pid, _rid, title, text in _pages(dump):
            if kind != "article":
                continue
            n += 1
            cm = height_cm(text) if "height" in text[:60000].lower() else None
            if cm is not None:
                k += 1
                f.write(f"{title.replace(chr(9), ' ')}\tP2048\t{cm:g}\n")
    print(f"{n:,} articles, {k:,} with a person's height -> {out}", file=sys.stderr)


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "height_cm":
        print(height_cm(sys.stdin.read()) or "")
    elif len(sys.argv) == 4 and sys.argv[1] == "extract":
        cmd_extract(sys.argv[2], sys.argv[3])
    else:
        sys.exit(__doc__)
