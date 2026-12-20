#!/usr/bin/env python3
"""Build one signed add-on for `install.py addon install` (the optional data files that are not part of a release).

    addon_build.py build --name wikilinks|se-howto|scripture|... --file FILE --out OUT --version V --fits RELEASE_ID [--fits ...]
                         --key KEY.pem [--compress none|xz] [--title T] [--licence-name N] [--licence-url U] [--notice-file F]
    addon_build.py check OUT --name NAME --pubkey KEY.pub|HEX      (what the installer will accept: signature, size, sha256, rules)

`build` writes OUT/addons/<name>/manifest.json, manifest.json.sig and files/<file>[.xz]. OUT is laid out so that copying it over
the root of the Hugging Face dataset (next to latest.json and the release) puts the add-on where `install.py addon install` reads
it. It uploads nothing. The signature is the release's: a raw ed25519 signature over manifest.json bytes, made by
hf_dataset.sign (the `cryptography` package, else `openssl pkeyutl -rawin`). The key file is given on the command line; this tool
never looks for one.

--fits takes a release id or a pattern (`rc15`, `rc15*`). --compress xz stores the file as .xz (the installer verifies the stored
bytes and the decoded file, as for a release). Default none: the SQLite files barely shrink.

Standard library only (plus openssl or cryptography to sign).
"""
import argparse
import hashlib
import json
import lzma
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "installer"))
sys.path.insert(0, HERE)
import install as inst  # noqa: E402
import hf_dataset  # noqa: E402  (sign())


def _licence(name: str) -> str:
    """A licence text of release/licenses/, for a notice that must carry it whole (WordNet's asks for it on every copy)."""
    with open(os.path.join(HERE, "licenses", name), encoding="utf-8") as f:
        return "\n".join(ln.rstrip() for ln in f).strip()


CC_BY_SA = ("CC BY-SA 4.0", "https://creativecommons.org/licenses/by-sa/4.0/")
DEFAULTS = {
    "wikilinks": {
        "title": "Wikipedia links and citations (wikilinks.sqlite)",
        "description": "The links English Wikipedia articles carry (external links, further reading, cited pages) with the sentence each citation supports. "
                       "Used by the search card and the W / C breadth rows. Built by importer/wikiext.py.",
        "licence": CC_BY_SA,
        "notice": ("Contains data derived from English Wikipedia (https://en.wikipedia.org): the addresses its editors link from each article, "
                   "the section and the sentence a citation is attached to, and the titles of cited pages. Wikipedia text (c) Wikipedia "
                   "contributors, licensed under the Creative Commons Attribution-ShareAlike 4.0 License "
                   "(https://creativecommons.org/licenses/by-sa/4.0/). The history page of each article lists its authors. "
                   "Changes: reduced to link, section, sentence and domain-count tables by Logout (importer/wikiext.py). "
                   "This file is shared under the same licence, CC BY-SA 4.0."),
    },
    "se-howto": {
        "title": "Stack Exchange how-to index (se-howto.sqlite)",
        "description": "Questions from 45 Stack Exchange sites with a short excerpt of the best answer, used to answer how-to searches. Built by tools/se-howto.py.",
        "licence": CC_BY_SA,
        "notice": ("Contains content from Stack Exchange network sites (the official data dump, uploaded by Stack Exchange, Inc.), licensed under "
                   "Creative Commons Attribution-ShareAlike: CC BY-SA 2.5, 3.0 or 4.0 by the date of each answer "
                   "(https://creativecommons.org/licenses/by-sa/4.0/). Each result that shows an excerpt links the question, names the asker "
                   "and the answer's author with a link to each profile, and marks the licence version. Excerpts are cut and have markup and "
                   "code blocks removed. Changes: titles, tags and excerpts reduced and re-indexed by Logout (tools/se-howto.py). "
                   "This file is shared under CC BY-SA 4.0."),
    },
    "nearmap": {
        "title": "Nearby map (nearmap.sqlite)",
        "description": "US roads, water, parks and place names at zoom 8 to 13, from which the engine draws the small map of the Nearby box. Built by nearmap/slim.py.",
        "licence": ("ODbL 1.0", "https://opendatacommons.org/licenses/odbl/1-0/"),
        "notice": ("Contains information from OpenStreetMap (https://www.openstreetmap.org/copyright), (c) OpenStreetMap contributors, made available under the Open "
                   "Database License 1.0 (https://opendatacommons.org/licenses/odbl/1-0/). Tile schema (c) OpenMapTiles (https://openmaptiles.org/), CC BY 4.0. "
                   "Changes: cut to the layers, zooms and names a small map needs by Logout (nearmap/slim.py). Every map drawn from it shows: "
                   "(c) OpenMapTiles (c) OpenStreetMap contributors. This file is shared under the ODbL 1.0."),
    },
    "sitenav": {
        "title": "Card site sections (sitenav.jsonl)",
        "description": "For a card's official site, the few sections a person most often wants (tickets, shop, support, ...), taken from "
                       "the site's own home page menu, its sitemap or Common Crawl's copy of its home page. Built by tools/site-nav.py.",
        "licence": ("CC0 1.0", "https://creativecommons.org/publicdomain/zero/1.0/"),
        "notice": ("Addresses and link labels read from the home page menus and sitemaps of the official sites (fetched politely, "
                   "robots.txt obeyed) and from Common Crawl's copies (https://commoncrawl.org, used under its terms of use). Only a "
                   "site's own section addresses and their short labels are kept: no page text. The selection and this file are "
                   "dedicated to the public domain under CC0 1.0 by Logout (tools/site-nav.py)."),
    },
    "cardlinks": {
        "title": "Card links from Wikidata (cardlinks.sqlite)",
        "description": "The links Wikidata records for a topic (accounts, film, music, games, books, sport and business sites), made into "
                       "addresses with Wikidata's own formatter URLs. Built by tools/card-links.py.",
        "licence": ("CC0 1.0", "https://creativecommons.org/publicdomain/zero/1.0/"),
        "notice": ("Contains data from Wikidata (https://www.wikidata.org), available under the Creative Commons CC0 1.0 Universal "
                   "public domain dedication. Changes: the chosen identifier fields joined to English Wikipedia titles and made "
                   "into addresses by Logout (tools/card-links.py). This file is shared under CC0 1.0."),
    },
    "words": {
        "title": "Word definitions (words.sqlite)",
        "description": "110,000 English words with their definitions, pronunciation and irregular forms, for \"define ...\" searches, and their synonyms and opposites. "
                       "Built by tools/build_words.py.",
        "licence": ("CC BY 4.0", "https://creativecommons.org/licenses/by/4.0/"),
        "notice": ("Open English WordNet 2025 (https://en-word.net/), Copyright (c) 2019-present The Open English WordNet Team, CC BY 4.0. "
                   "Derived from Princeton WordNet 3.1, Copyright 2011 by Princeton University, under the WordNet License; both provided as is, "
                   "without warranty. Changes: definitions, pronunciations, irregular forms, synonyms and opposites selected and stored in a new layout by Logout "
                   "(tools/build_words.py); their text is unchanged.\n\n" + _licence("WNDB_License-OEWN.txt")),
    },
    "translate": {
        "title": "Translation model (Hy-MT2-1.8B-Q4_K_M.gguf)",
        "description": "Tencent's Hy-MT2 1.8B translation model, 4-bit (Q4_K_M), for translations in the answer box: \"hello in spanish\", "
                       "\"translate gracias\", 34 languages. Run on this computer by llama.cpp's server, which the program carries. "
                       "The file is Tencent's, unmodified (huggingface.co/tencent/Hy-MT2-1.8B-GGUF).",
        "licence": ("Apache-2.0", "https://www.apache.org/licenses/LICENSE-2.0"),
        "notice": ("Hy-MT2-1.8B-GGUF by Tencent, from https://huggingface.co/tencent/Hy-MT2-1.8B-GGUF, the file Hy-MT2-1.8B-Q4_K_M.gguf, "
                   "unmodified. Its licence follows in full.\n\n" + _licence("LICENSE-Hy-MT2-1.8B-GGUF.txt")),
    },
    "phrases": {
        "title": "Ready translations (translate-table.sqlite)",
        "description": "6,400 common English words and phrases translated ahead of time into 33 languages, for translations in the answer box "
                       "without running a model: \"thank you in japanese\", \"the check please in spanish\". A word with two meanings lists both. "
                       "Built by tools/build_translate_table.py.",
        "licence": ("CC0 1.0", "https://creativecommons.org/publicdomain/zero/1.0/"),
        "notice": ("The English list was written by Logout. The translations are machine translations made with Tencent's Hy-MT2-30B-A3B model "
                   "(https://huggingface.co/tencent/Hy-MT2-30B-A3B-FP8, Apache-2.0), selected and checked by Logout "
                   "(tools/build_translate_table.py); they are provided as is, without warranty. This file is shared under CC0 1.0."),
    },
    "works": {
        "title": "Films and albums by person (works.sqlite)",
        "description": "Films and albums with an English Wikipedia article, their year, and who directed, appears in or performed them, for searches like "
                       "\"movies with tom hanks\". Built by tools/build_works.py.",
        "licence": ("CC0 1.0", "https://creativecommons.org/publicdomain/zero/1.0/"),
        "notice": ("Contains data from Wikidata (https://www.wikidata.org), available under the Creative Commons CC0 1.0 Universal "
                   "public domain dedication. Changes: the director, cast and performer statements of films and albums joined to English Wikipedia "
                   "titles and stored in a new layout by Logout (tools/build_works.py). This file is shared under CC0 1.0."),
    },
    "meds": {
        "title": "Passages of medicine labels (meds.json.gz)",
        "description": "What the U.S. labels of medicines say about side effects, uses and warnings, quoted unaltered, for searches like "
                       "\"ibuprofen side effects\". Built by tools/build_meds.py.",
        "licence": ("CC0 1.0", "https://creativecommons.org/publicdomain/zero/1.0/"),
        "notice": ("Contains data from openFDA (https://open.fda.gov), available under the Creative Commons CC0 1.0 Universal public domain "
                   "dedication. FDA: \"Do not rely on openFDA to make decisions regarding medical care.\" Changes: passages chosen from the labels and stored in a "
                   "new layout by Logout (tools/build_meds.py); their text is unaltered. Not endorsed by FDA. This file is shared under CC0 1.0."),
    },
    "scripture": {
        "title": "Scripture passages (scripture.sqlite)",
        "description": "The text of the Bible (six English translations including the Douay-Rheims, the JPS 1917 Tanakh, Hebrew and Greek), the Quran (Arabic, the "
                       "Clear Quran in English), the Bhagavad Gita (Sanskrit and English), the Dhammapada (Pali and English) and the Baltimore "
                       "Catechism No. 2, for the passage card "
                       "and its choice of version. Built by tools/build_scripture.py.",
        "licence": ("Public domain, CC0 1.0, CC BY 3.0, CC BY 4.0 and CC BY-ND 4.0, by text (see the notice)", "https://creativecommons.org/licenses/by-nd/4.0/"),
        "notice": ("Each text is under its own terms. "
                   "Public domain: King James Version, Berean Standard Bible, World English Bible, American Standard Version (1901), "
                   "Young's Literal Translation, JPS Tanakh (1917), Westminster Leningrad Codex, the Byzantine Greek New Testament and the "
                   "Douay-Rheims Bible (American Edition, 1899), "
                   "as published by eBible.org; the Mahasangiti "
                   "Tipitaka Pali text, via SuttaCentral; The Bhagavad-Gita translated by Annie Besant with its Sanskrit text, via "
                   "Wikisource; A Catechism of Christian Doctrine No. 2 (1885), via Project Gutenberg. "
                   "Changes to these: paragraph signs, the square brackets round supplied words and inline verse numbers removed; "
                   "the Hebrew, Greek and Douay-Rheims texts filed under the English chapter and verse. "
                   "Versification data: STEPBible.org, Tyndale House Cambridge, CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/; "
                   "STEPBible.github.io/STEPBible-Data), reduced to a Douay-Rheims to KJV verse table. "
                   "CC0 1.0: the Dhammapada translated by Bhikkhu Sujato (SuttaCentral). "
                   "Clear Quran: Translation by Talal Itani, ClearQuran.com (https://clearquran.com), CC BY-ND 4.0 with the "
                   "translator's added permission to reformat and to use commercially; the wording is unchanged. "
                   "Arabic Quran: Tanzil Quran Text (Uthmani, Version 1.1), Copyright (C) 2007-2026 Tanzil Project, License: Creative "
                   "Commons Attribution 3.0. This copy of the Quran text is carefully produced, highly verified and continuously "
                   "monitored by a group of specialists at Tanzil Project. TERMS OF USE: Permission is granted to copy and distribute "
                   "verbatim copies of this text, but CHANGING IT IS NOT ALLOWED. This Quran text can be used in any website or "
                   "application, provided that its source (Tanzil Project) is clearly indicated, and a link is made to tanzil.net to "
                   "enable users to keep track of changes. This copyright notice shall be included in all verbatim copies of the "
                   "text, and shall be reproduced appropriately in all files derived from or containing substantial portion of this "
                   "text. Please check updates at: http://tanzil.net/updates/ . The Arabic text is stored unchanged."),
    },
}


def stored(src: str, dst_dir: str, rel: str, compress: str):
    """Put the file in dst_dir/files/ (hard link or copy; or xz), -> (stored path, transport entry or None)."""
    os.makedirs(os.path.join(dst_dir, "files"), exist_ok=True)
    if compress == "none":
        dst = os.path.join(dst_dir, "files", rel)
        if os.path.exists(dst):
            os.remove(dst)
        try:
            os.link(src, dst)
        except OSError:
            shutil.copyfile(src, dst)
        return dst, None
    dst = os.path.join(dst_dir, "files", rel + ".xz")
    with open(src, "rb") as fi, lzma.open(dst, "wb", preset=6) as fo:
        shutil.copyfileobj(fi, fo, 1 << 20)
    sha, n = inst.file_digest(dst)
    return dst, {"encoding": "xz", "bytes": n, "sha256": sha}


def build(a) -> dict:
    d = DEFAULTS[a.name]
    spec = inst.ADDONS[a.name]
    if os.path.basename(a.file) != spec["file"]:
        raise SystemExit(f"{a.file}: the {a.name} add-on is the file {spec['file']}")
    if not os.path.isfile(a.file):
        raise SystemExit(f"{a.file}: no such file")
    sha, n = inst.file_digest(a.file)
    out = os.path.join(a.out, "addons", a.name)
    os.makedirs(out, exist_ok=True)
    _p, t = stored(a.file, out, spec["file"], a.compress)
    notice = open(a.notice_file, encoding="utf-8").read() if a.notice_file else d["notice"]
    m = {"format": inst.ADDON_FORMAT, "kind": "addon", "name": a.name, "version": a.version,
         "title": a.title or d["title"], "description": d["description"], "fits_releases": a.fits,
         "licence": {"name": a.licence_name or d["licence"][0], "url": a.licence_url or d["licence"][1]},
         "notice": notice, "total_bytes": n, "files": [{"path": spec["file"], "bytes": n, "sha256": sha}]}
    if t:
        m["transport"] = {"files": {spec["file"]: t}}
    body = (json.dumps(m, indent=1, sort_keys=True) + "\n").encode()
    inst.check_addon_manifest(body, a.name)                       # what we write must be what the installer accepts
    sig = hf_dataset.sign(a.key, body)
    with open(os.path.join(out, "manifest.json"), "wb") as f:
        f.write(body)
    with open(os.path.join(out, "manifest.json.sig"), "wb") as f:
        f.write(sig)
    return {"addon": a.name, "version": a.version, "dir": out, "bytes": n, "sha256": sha, "stored_bytes": (t or {"bytes": n})["bytes"]}


def check(a) -> dict:
    pub = inst.load_pubkey(a.pubkey)
    base = os.path.join(a.out, "addons", a.name)
    body = open(os.path.join(base, "manifest.json"), "rb").read()
    if not inst.ed25519_verify(pub, body, open(os.path.join(base, "manifest.json.sig"), "rb").read()):
        raise inst.InstallError(f"{base}/manifest.json.sig does not verify with the given key")
    m = inst.check_addon_manifest(body, a.name)
    f = m["files"][0]
    t = (m.get("transport") or {}).get("files", {}).get(f["path"])
    p = os.path.join(base, "files", f["path"] + (".xz" if t else ""))
    sha, n = inst.file_digest(p)
    want = t or f
    if (n, sha) != (want["bytes"], want["sha256"]):
        raise inst.InstallError(f"{p}: {n} bytes / {sha[:16]}..., the manifest says {want['bytes']} / {want['sha256'][:16]}...")
    return {"addon": a.name, "ok": True, "bytes": f["bytes"]}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    b = sp.add_parser("build")
    b.add_argument("--name", required=True, choices=sorted(inst.ADDONS))
    b.add_argument("--file", required=True)
    b.add_argument("--out", required=True)
    b.add_argument("--version", required=True)
    b.add_argument("--fits", action="append", required=True, help="a release id or pattern the add-on works with (repeatable)")
    b.add_argument("--key", required=True, help="PEM private key (the release key for a real add-on)")
    b.add_argument("--compress", choices=["none", "xz"], default="none")
    b.add_argument("--title")
    b.add_argument("--licence-name")
    b.add_argument("--licence-url")
    b.add_argument("--notice-file", help="replace the built-in NOTICE text")
    c = sp.add_parser("check")
    c.add_argument("out")
    c.add_argument("--name", required=True, choices=sorted(inst.ADDONS))
    c.add_argument("--pubkey", required=True)
    a = ap.parse_args()
    try:
        r = build(a) if a.cmd == "build" else check(a)
    except (inst.InstallError, hf_dataset.DatasetError) as e:
        print(f"addon_build: REFUSED: {e}", file=sys.stderr)
        sys.exit(2)
    print(json.dumps(r, sort_keys=True))


if __name__ == "__main__":
    main()
