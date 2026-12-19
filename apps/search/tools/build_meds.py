#!/usr/bin/env python3
"""Build meds.json.gz: passages quoted from U.S. medicine labels, for the medicine card (serve/api/med_answers.py).

    build_meds.py fetch DIR            the weekly export of openFDA's drug labels into DIR (14 files, 1.8 GB), one at a time, 5 s apart;
                                       a file of this export that is there already is kept
    build_meds.py build DIR OUT.json.gz
    build_meds.py show OUT.json.gz NAME...

Source: https://open.fda.gov/data/downloads/ (drug/label), CC0 1.0 (docs/legal/SEARCH-DATA-SOURCES.md). The text is the maker's, as filed with
FDA; FDA: "Do not rely on openFDA to make decisions regarding medical care."

What is kept: for each medicine name, up to three passages (side effects, uses, warnings), each an exact run of the label's own text, with the
product, the label's date and its DailyMed number. Nothing is rewritten. Rules:
  * one active ingredient; an approved product (NDA, ANDA, BLA) or, for the over-the-counter names in OTC, a monograph one ("M..."). Homeopathic and
    unapproved products have neither
  * no product for infants, children or animals
  * prescription medicines: the part written for patients (Medication Guide, Patient Information). Text written for doctors is not used: a
    medicine that has nothing else has no card
  * only text that kept its list marks: without them the items run together ("feel faint vomit blood have bloody stools")
"""
from __future__ import annotations

import collections
import glob
import gzip
import json
import os
import re
import sys
import time
import urllib.request
import zipfile

INDEX = "https://api.fda.gov/download.json"
UA = "logout-search/1 (+https://logout.cloud)"
FORMAT = 1
ROW = 380                                      # the page and the gateway show 400 characters a row
MIN_NAMES = 300
BULLETS = "•●■▪"
# sold without a prescription under a monograph, so without an application number of their own
OTC = {"acetaminophen", "aspirin", "diphenhydramine", "guaifenesin", "dextromethorphan", "pseudoephedrine", "phenylephrine", "bismuth subsalicylate", "docusate", "loperamide",
       "famotidine", "calcium carbonate", "simethicone", "bisacodyl", "doxylamine", "chlorpheniramine", "meclizine", "naproxen", "ibuprofen", "cetirizine", "fexofenadine",
       "loratadine", "omeprazole", "polyethylene glycol 3350", "minoxidil"}
OTC_BRANDS = {"advil", "aleve", "motrin ib", "tylenol extra strength", "tylenol regular strength", "benadryl", "sudafed", "sudafed pe", "mucinex", "robitussin", "pepto bismol", "bayer aspirin", "zyrtec",
              "claritin", "allegra", "pepcid", "pepcid ac", "prilosec otc", "miralax", "imodium", "imodium a-d", "tums", "dulcolax", "unisom", "bonine", "gas-x", "colace", "ecotrin", "rogaine"}
ALSO = {"tylenol": "tylenol extra strength", "pepcid": "pepcid ac", "imodium": "imodium a-d", "prilosec": "prilosec otc", "paracetamol": "acetaminophen", "miralax": "miralax"}
# not a medicine to most who type it
NOT = {"alcohol", "caffeine", "nicotine", "oxygen", "nitrogen", "water", "sodium chloride", "potassium chloride", "iron", "zinc", "menthol", "camphor", "dextrose", "salicylic acid", "glycerin", "air",
       "helium", "ethanol", "isopropyl alcohol", "sodium fluoride", "zinc oxide", "petrolatum", "dimethicone", "cocaine", "testosterone", "insulin", "estrogen", "cannabidiol", "copper"}
NO_USES = {"lithium"}                           # "lithium uses": batteries
# brands whose own label is not in the export with its names, or has nothing to quote: the card shows the plain medicine's label and says so.
# One ingredient, the same form and the same uses (not propecia: finasteride's plain label is for another use)
BRAND_OF = {"prozac": "fluoxetine", "lexapro": "escitalopram", "cymbalta": "duloxetine", "neurontin": "gabapentin", "glucophage": "metformin", "ambien": "zolpidem", "klonopin": "clonazepam",
            "ativan": "lorazepam", "singulair": "montelukast", "seroquel": "quetiapine", "abilify": "aripiprazole", "lipitor": "atorvastatin", "zocor": "simvastatin", "crestor": "rosuvastatin",
            "norvasc": "amlodipine", "cozaar": "losartan", "celexa": "citalopram", "effexor": "venlafaxine", "wellbutrin": "bupropion", "valium": "diazepam", "strattera": "atomoxetine",
            "vyvanse": "lisdexamfetamine", "cialis": "tadalafil", "flomax": "tamsulosin", "mobic": "meloxicam", "celebrex": "celecoxib", "topamax": "topiramate", "lamictal": "lamotrigine",
            "keppra": "levetiracetam", "zyprexa": "olanzapine", "protonix": "pantoprazole", "coumadin": "warfarin", "zoloft": "sertraline", "xanax": "alprazolam"}
SALT = re.compile(r" (?:hydrochloride|hydrobromide|sodium|potassium|calcium|magnesium|maleate|besylate|mesylate|tartrate|succinate|fumarate|phosphate|sulfate|acetate|citrate|oxalate|bitartrate|"
                  r"trihydrate|monohydrate|dihydrate|anhydrous|hemihydrate|hemifumarate|tosylate|medoxomil|disoproxil|propionate|furoate|dipropionate|valerate|hyclate|etexilate|bromide|nitrate|"
                  r"tromethamine|pamoate|malate|lactate|saccharate|gluconate|dimesylate|esylate|xinafoate|cilexetil|proxetil|axetil|marboxil|alafenamide|micronized|s-malate|strontium|free base)\b.*$")
YOUNG = re.compile(r"\b(?:infants?|infant's|child(?:ren)?(?:'?s)?|kids?|pediatric|junior|jr|baby|toddler|dogs?|cats?|veterinary)\b", re.I)
TYPO = re.compile(r"\bi f\b|\bcol\b|\btoothach\b|\bexpereince\b")     # slips in a maker's filing: another label of the same medicine is taken when there is one
HEAD = re.compile(r"(?:What|How|Who|When|Why)\s[^.?!;“”\"" + BULLETS + r"]{4,150}\?")


def norm(s: str) -> str:
    return " ".join(s.split())


def heads(t: str) -> list[tuple[int, int, str]]:
    """The question headings of a patient text. 'see "What are the possible side effects of X?"' points at one and is not one."""
    out = []
    for m in HEAD.finditer(t):
        pre, post = t[max(0, m.start() - 8):m.start()].rstrip(), t[m.end():m.end() + 3].lstrip()
        if pre[-1:] in tuple("“\"'‘”(") or re.search(r"\b(?:see|section|titled|called)$", pre, re.I) or post[:1] in tuple("”\"'’)"):
            continue
        out.append((m.start(), m.end(), m.group(0)))
    return out


def part(t: str, rx: str) -> str:
    """The longest section whose heading fits, with its heading: text[a:b] as it stands."""
    hs, best = heads(t), ""
    for i, (a, b, h) in enumerate(hs):
        end = hs[i + 1][0] if i + 1 < len(hs) else len(t)
        if re.search(rx, h, re.I) and end - b > 60 and end - a > len(best):
            best = t[a:end].strip()
    return best


def pieces(t: str, most: int, n: int = ROW) -> list[str]:
    """t from its start in at most `most` runs of at most n characters, each ending where a sentence ends, or else a list item. Never after a
    colon: what it announces would be missing. [] when a run has no such end."""
    out = []
    while t and len(out) < most:
        if len(t) <= n:
            out.append(t)
            break
        full = [m.end() for m in re.finditer(rf"(?<!\s\d)[.!](?=\s+(?:[A-Z{BULLETS}]|\d\.\s))", t[:n + 2])]
        item = [m.start() for m in re.finditer(rf"\s[{BULLETS}]", t[:n + 2])]
        ends = [e for e in full if n * 0.45 < e <= n] or [e for e in item if n * 0.35 < e <= n and not t[:e].rstrip().endswith(":")]
        if not ends and len(out) + 1 < most:                   # nowhere else: before the item a colon announces, as that item is the next run
            ends = [e for e in item if n * 0.35 < e <= n]
        if not ends:
            return []
        out.append(t[:max(ends)].rstrip())
        t = t[max(ends):].lstrip()
    while out and out[-1].endswith(":"):                       # "It is used:" and then the end of the row
        out.pop()
    return out


def marked(t: str) -> bool:
    return sum(t.count(c) for c in BULLETS) >= 2


def once(rows: list[str]) -> list[str]:
    """The same without a passage that repeats one before it: a label's warnings hold its "Stop use and ask a doctor if" again."""
    out: list[str] = []
    for r in rows:
        if not any(r[:50] in o or o[:50] in r for o in out):
            out.append(r)
    return out


def rows_side(x: dict) -> list[str]:
    t = x["patient"]
    if t:
        side = part(t, r"side effects")
        if not side or not marked(side):
            return []
        m = re.search(r"(?:The )?[Mm]ost common side effects\b", side)
        at = m.start() if m and m.start() > 80 else None
        groups = [pieces(side[:at].rstrip(), 2)] + ([pieces(side[at:], 2)] if at else [])
        if x["boxed"]:                                         # its strongest warning comes first, or there is no card
            first = part(t, r"most important information")
            groups.insert(0, pieces(first, 2) if first else [])
        return [p for g in groups for p in g] if all(groups) else []
    groups = [pieces(x[k], 2) for k in ("when_using", "stop_use") if x[k]]
    return once([p for g in groups for p in g] + pieces(x["warnings"], 2)) if groups and all(groups) and marked(x["stop_use"] + x["when_using"]) else []


def rows_uses(x: dict) -> list[str]:
    if x["patient"]:
        # "What is GLUMETZA?", not "What is type 2 diabetes?"
        own = "|".join(re.escape(w) for w in (x["name"].split()[0], re.split(r"[^\w-]", x["brand"].lower())[0], "nsaid", "nonsteroidal") if w)
        t = part(x["patient"], rf"^What (?:is|are) (?!the |in |a )(?=[^?]*(?:{own}))[^?]{{2,90}}\?$")
        return pieces(t, 2) if re.search(r"\bused\b|\btreat", t[:700]) else []
    t = x["uses"]
    return pieces(t, 2) if x["otc"] and t and (marked(t) or len(t) < 130) else []


def rows_warn(x: dict) -> list[str]:
    if x["patient"]:
        return pieces(part(x["patient"], r"most important information"), 3)
    return once(pieces(x["stop_use"], 2) + pieces(x["warnings"], 3)) if marked(x["warnings"]) else []


TEXTS = ("patient", "stop_use", "when_using", "uses", "warnings")
PARTS = {"side": rows_side, "uses": rows_uses, "warn": rows_warn}


def label(r: dict) -> dict | None:
    """One label, its fields in one line each, or None when it is not used."""
    a = r.get("openfda") or {}
    subs = a.get("substance_name") or []
    brand, app = norm((a.get("brand_name") or [""])[0]), (a.get("application_number") or [""])[0]
    if len(subs) != 1 or not brand or YOUNG.search(brand) or not re.match(r"(?:NDA|ANDA|BLA|M)\d", app):
        return None
    one = lambda k: norm((r.get(k) or [""])[0])                                                                                # noqa: E731
    sub = subs[0].lower()
    name = SALT.sub("", sub)
    otc = "OTC" in (a.get("product_type") or [""])[0]
    if app.startswith("M") and not (otc and name in OTC):
        return None
    text = " ".join(one(k) for k in ("stop_use", "indications_and_usage", "warnings"))
    if otc and re.search(r"\b(?:your|the|if) child\b", text[:1200], re.I):
        return None
    return {"name": name, "brand": brand, "maker": norm((a.get("manufacturer_name") or [""])[0]), "set": r["set_id"], "date": r["effective_time"], "app": app, "otc": otc,
            "oral": "ORAL" in (a.get("route") or []), "orig": bool((a.get("is_original_packager") or [False])[0]), "boxed": bool(r.get("boxed_warning")),
            "patient": one("spl_medguide") or one("spl_patient_package_insert"), "stop_use": one("stop_use"), "when_using": one("when_using"), "uses": one("indications_and_usage"), "warnings": one("warnings")}


def labels(folder: str):
    files = sorted(glob.glob(os.path.join(folder, "drug-label-*.json.zip")))
    if not files:
        raise SystemExit(f"{folder}: no drug-label files")
    want = int(re.search(r"-of-(\d+)", files[0]).group(1))
    if len(files) != want:
        raise SystemExit(f"{folder}: {len(files)} of {want} files")
    for f in files:
        with zipfile.ZipFile(f) as z:
            d = json.load(z.open(z.namelist()[0]))
        labels.day = d["meta"]["last_updated"]
        yield from d["results"]


def build(rows, day: str = "", floor: int = MIN_NAMES) -> dict:
    by, seen = collections.defaultdict(list), collections.defaultdict(list)
    for r in rows:
        x = label(r)
        if not x:
            continue
        seen[x["name"]].append({"plain": SALT.sub("", x["brand"].lower()) == x["name"]})
        ready = {k: f(x) for k, f in PARTS.items()}
        ready = {k: v for k, v in ready.items() if v}
        if not ready:
            continue
        for k, v in ready.items():                             # nothing but the label's own words, in its own order
            whole = [x[c] for c in TEXTS]
            if not all(any(t in w for w in whole) and len(t) <= ROW for t in v):
                raise SystemExit(f"{x['set']}: a passage that is not the label's own text")
        x["ready"] = ready
        for c in TEXTS:
            del x[c]
        b = re.sub(r"[®™]| tm$", "", x["brand"].lower())
        x["plain"] = SALT.sub("", b) == x["name"]              # "Metformin Hydrochloride", not Glumetza and not "Alprazolam XR"
        if x["name"] not in NOT:
            by[x["name"]].append(x)
        if b != x["name"] and x["name"] not in b and (b in OTC_BRANDS or (x["app"][:3] in ("NDA", "BLA") and len(b) > 3 and not x["otc"])) and b not in NOT:
            by[b].append(dict(x, own=True))
    out, used = {}, {}

    def keep(x: dict, k: str) -> list:
        used[x["set"]] = [x["brand"], x["name"], x["maker"], x["date"], int(x["boxed"]), int(x["otc"])]
        return [x["set"], x["ready"][k]]

    for name, xs in by.items():
        if not re.fullmatch(r"[a-z][a-z0-9' .-]{2,50}", name):
            continue
        got = {}
        for k in PARTS:
            c = [x for x in xs if k in x["ready"]]
            if not c:
                continue
            if c[0].get("own"):                                # a brand: the maker's own first product of that name (Ozempic the injection, not the later tablets)
                best = max(c, key=lambda x: (not TYPO.search(" ".join(x["ready"][k])), -int(re.sub(r"\D", "", x["app"])), x["orig"], x["date"], x["set"]))
                got[k] = keep(best, k)
                continue
            # a medicine's own name: a product sold under just that name. One sold only under brands: its first brand. One sold under its own name
            # whose plain labels have nothing to quote: no card, for the brands left are for something special (Hemangeol, propranolol for infants)
            if any(x["plain"] for x in seen[name]):
                c = [x for x in c if x["plain"]]
                if not c:
                    continue
            else:
                first = min(int(re.sub(r"\D", "", x["app"])) for x in c)
                c = [x for x in c if int(re.sub(r"\D", "", x["app"])) == first]
            # what is sold without a prescription answers "used for"; the text for patients answers side effects more fully
            best = max(c, key=lambda x: (x["oral"], (not x["otc"]) if k == "side" else x["otc"], k == "side" and any(re.match(r"(?:The )?[Mm]ost common", r) for r in x["ready"][k]), not TYPO.search(" ".join(x["ready"][k])), x["orig"], x["date"], x["set"]))
            got[k] = keep(best, k)
        if got:
            out[name] = got
    for name in NO_USES & set(out):
        out[name].pop("uses", None)
    for brand, name in BRAND_OF.items():
        for k, v in out.get(name, {}).items():
            out.setdefault(brand, {}).setdefault(k, [*v, 1])   # 1: the plain medicine's label, not the brand's own
    for also, name in ALSO.items():
        if also not in out and name in out:
            out[also] = out[name]
    if len(out) < floor:
        raise SystemExit(f"{len(out)} names: expected at least {floor}")
    return {"format": FORMAT, "day": day or getattr(labels, "day", ""), "source": "openFDA drug labels, https://open.fda.gov", "licence": "CC0 1.0", "labels": used, "names": out}


def fetch(folder: str) -> None:
    os.makedirs(folder, exist_ok=True)
    get = lambda u: urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": UA}), timeout=900)                # noqa: E731
    d = json.load(get(INDEX))["results"]["drug"]["label"]
    mark = os.path.join(folder, "export")
    if not os.path.exists(mark) or open(mark).read() != d["export_date"]:
        for f in glob.glob(os.path.join(folder, "drug-label-*.json.zip*")):
            os.unlink(f)
        open(mark, "w").write(d["export_date"])
    for p in d["partitions"]:
        name = p["file"].rsplit("/", 1)[1]
        if not p["file"].startswith("https://download.open.fda.gov/") or not re.fullmatch(r"drug-label-\d{4}-of-\d{4}\.json\.zip", name):
            raise SystemExit(f"unexpected file {p['file']}")
        out = os.path.join(folder, name)
        if os.path.exists(out):
            continue
        with get(p["file"]) as r, open(out + ".part", "wb") as o:
            while b := r.read(1 << 20):
                o.write(b)
        with zipfile.ZipFile(out + ".part") as z:
            if z.testzip():
                raise SystemExit(f"{name}: damaged")
        os.replace(out + ".part", out)
        time.sleep(5)


def main(a: list[str]) -> None:
    if a[:1] == ["fetch"] and len(a) == 2:
        fetch(a[1])
    elif a[:1] == ["build"] and len(a) == 3:
        d = build(labels(a[1]))
        with open(a[2] + ".part", "wb") as f, gzip.GzipFile(fileobj=f, mode="wb", mtime=0) as g:
            g.write(json.dumps(d, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
        os.replace(a[2] + ".part", a[2])
        n = collections.Counter(k for v in d["names"].values() for k in v)
        print(f"{a[2]}: {len(d['names'])} names, {len(d['labels'])} labels, {dict(n)}, labels of {d['day']}, {os.path.getsize(a[2]):,} bytes")
    elif a[:1] == ["show"] and len(a) > 2:
        d = json.load(gzip.open(a[1]))
        for n in a[2:]:
            for k, (s, rows, *_) in d["names"].get(n, {}).items():
                print(f"\n{n} / {k}: {d['labels'][s]}")
                for r in rows:
                    print(f"   [{len(r)}] {r}")
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
