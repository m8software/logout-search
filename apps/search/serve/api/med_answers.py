"""What a medicine's U.S. label says: "ibuprofen side effects", "what is metformin used for", "zoloft warnings".

    parse(q, names) -> {"name", "want": "side" | "uses" | "warn"} or None
    card(asked, Meds(path)) -> an info card, or None

The passages are the maker's own words as filed with FDA, from openFDA's weekly export (CC0), in meds.json.gz (tools/build_meds.py, SEARCH_MEDS).
Nothing is fetched for a search. Rules:
  * quoted, never reworded, and never advice. The card names the product, the maker and the label's date
  * only a question of one of those three kinds about one medicine. A bare name, a dose, another medicine or a drink beside it, pregnancy, children
    and animals have no card: the label's general text does not answer them
  * a label with a boxed warning opens with it (the build sees to it)
  * no card at all once the labels are more than STALE_DAYS old: a refresh that stopped must not leave old warnings showing
"""
from __future__ import annotations

import calendar
import gzip
import json
import os
import re
import threading
import time

import info_card

FORMAT = 1
_SE = r"(?:side effects?|adverse (?:effects|reactions))"
_KIND = r"(?:(?:common|serious|possible|main|bad|known|most common|all|the) )*"
_FORMS = [(want, re.compile("^" + p + "$")) for want, p in (
    ("side", rf"(?:what (?:are|r) |what s |list of )?{_KIND}{_SE} (?:of|from|for|with|to) (?:taking |using )?(.+)"),
    ("side", rf"(?:what |which )?{_KIND}{_SE} (?:does|do|can) (.+?) (?:have|cause)"), ("side", rf"(?:does|do|can) (.+?) (?:have|cause) (?:any )?{_KIND}{_SE}"), ("side", rf"(.+?) {_KIND}{_SE}"),
    ("uses", r"what (?:is|are) (.+?) (?:used (?:for|to treat)|prescribed for|for|good for)"), ("uses", r"what does (.+?) (?:treat|do)"),
    ("uses", r"(.+?) (?:uses|used for|indications?)"), ("uses", r"uses (?:of|for) (.+)"),
    ("warn", r"(?:boxed |black box |label |fda )?warnings? (?:for|of|on|about) (.+)"), ("warn", r"(.+?) (?:boxed |black box |label |fda )?warnings?(?: label)?"))]
_TAIL = re.compile(r" (?:pills?|tablets?|capsules?|medication|medicine|drug|injections?|shots?)$")
_SALT = re.compile(r" (?:hydrochloride|hcl|sodium|potassium|calcium|besylate|maleate|succinate|tartrate|citrate)$")
STALE_DAYS = 30
TITLE = {"side": "Side effects", "uses": "Uses", "warn": "Warnings"}


class Meds:
    def __init__(self, path: str):
        with gzip.open(path, "rt", encoding="utf-8") as f:
            d = json.load(f)
        if d.get("format") != FORMAT:
            raise RuntimeError(f"{path}: not a medicines file of format {FORMAT}")
        self.names, self.labels, self.day = d["names"], d["labels"], d["day"]


_open: dict = {}
_lock = threading.Lock()


def opened(path: str) -> Meds:
    """The file, read again when a newer one has been put in its place (the weekly labels, data-update.sh meds: a rename, so a new inode)."""
    st = os.stat(path)
    key = (st.st_ino, st.st_mtime_ns)
    with _lock:
        if path not in _open or _open[path][0] != key:
            _open[path] = (key, Meds(path))
        return _open[path][1]


def maybe(q: str) -> bool:
    """A cheap look, so the file is opened for such a question only."""
    return bool(re.search(r"\b(?:side effects?|adverse|used for|uses?|treat|prescribed|for|do|good for|indications?|warnings?)\b", q.lower()))


def parse(q: str, names) -> dict | None:
    t = " ".join(re.sub(r"[^a-z0-9.' -]+", " ", q.lower().replace("’", "'").replace("what's", "what is")).split()).strip(" .")
    for want, rx in _FORMS:
        m = rx.match(t)
        if not m:
            continue
        name = re.sub(r"^(?:the )?(?:drug|medicine|medication) ", "", m.group(1).strip())
        for n in (name, _TAIL.sub("", name), _SALT.sub("", _TAIL.sub("", name))):
            if n in names:
                return {"name": n, "want": want}
    return None


def card(asked: dict, meds: Meds, now: float | None = None) -> dict | None:
    day = calendar.timegm(time.strptime(meds.day, "%Y-%m-%d"))
    if (time.time() if now is None else now) - day > STALE_DAYS * 86400:
        return None
    got = meds.names[asked["name"]].get(asked["want"])
    if not got:
        return None
    number, passages, plain = (*got, 0)[:3]
    brand, generic, maker, date, boxed, _otc = meds.labels[number]
    brand = brand.title() if brand.isupper() and len(brand) > 5 else brand
    who = brand if generic in brand.lower() else f"{brand} ({generic})"
    if plain:                                                   # "lexapro": the label of escitalopram, and the card says which
        who += f", the medicine in {asked['name'].title()}"
    rows = [info_card.row(t) for t in passages]
    if boxed and asked["want"] != "uses":
        rows[0]["sub"] = "This label has a boxed warning, the strongest kind FDA requires."
    when = time.strptime(date, "%Y%m%d")
    note = (f"Not medical advice: ask a doctor or pharmacist about your own medicine. Quoted from the U.S. label of {maker[:60]}, "   # at most 300 (the gateway's cap)
            f"{when.tm_mday} {calendar.month_abbr[when.tm_mon]} {when.tm_year}; the full label says more, and another product's can differ.")
    return info_card.card("meds", f"{TITLE[asked['want']]} on the label of {who[:90]}", rows, "openFDA drug labels", f"https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid={number}", note,
                          checked=day)
