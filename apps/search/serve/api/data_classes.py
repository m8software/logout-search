"""What kind of data every file of a release is, and what identity a part's key takes from it (phase 3, stage A).

One home for one fact: which files of a release a stored part may outlive. Before, every setting that pointed into a release
folder entered a part's key as the sha256 of the release's manifest, so the key moved with every release, daily. The classes:

  frozen   a file that does not change in a daily hop (models, ranker, kinds, places, hours, anchors, brands, typo words, the
           web text indexes, the pages vectors). Identity in the key: its own sha256 from the manifest. A part that read
           only such files keeps its key across a hop.
  weekly   a file the weekly writer changes (signals.bin). In the key like a frozen file: a weekly change misses by key,
           which is right, every part that read it is computed again that day.
  rows     SQLite files the daily writes row by row (lookup, registry, facts, pictures). NOT in the key. A part that read a
           row is found stale by the sweep (twin/pipeline_sweep.py) from the rows it read (readset.py), not by its key.
  global   index files whose statistics every query reads (wiki text, wiki vectors). NOT in the key, not even their names (the
           segment file names of text/wiki change in every daily). Bounded by the replay of every part that is not proven unaffected
           (design section 4.2).
  ignored  files no search reads (licence texts and the notice, which names the release id).

A file of a manifest that has no class here is an error, never "not in the key": tests/unit/test-search-data-classes.sh fails
for it, and the key refuses to be made (the stage then runs live). The stamp of a Tantivy or IVF folder repeats the release
id in `release.json` / `ivf.json`; the identity of those files leaves the id out, or the key would move every day for nothing.

Pure: standard library only. Nothing here runs unless SEARCH_IDENT=content (parts.py)."""
from __future__ import annotations

import hashlib
import json
import os

FROZEN, WEEKLY, ROWS, GLOBAL, IGNORED = "frozen", "weekly", "rows", "global", "ignored"
KEYED = (FROZEN, WEEKLY)                      # the classes whose file identity enters a key

# path or folder (a trailing slash) -> class; the longest match wins
CLASSES = (
    ("models/", FROZEN),
    ("ranker.json", FROZEN),
    ("kinds.sqlite", FROZEN),
    ("places-osm.sqlite", FROZEN),
    ("places-overture.sqlite", FROZEN),
    ("hours-web.sqlite", FROZEN),
    ("anchor-phrases.sqlite", FROZEN),
    ("brand-sites.tsv", FROZEN),
    ("typo-words.txt", FROZEN),
    ("gov-states.json", FROZEN),
    ("areas.sqlite", FROZEN),
    ("english.stop", FROZEN),
    ("text/sites/", FROZEN),
    ("text/typo/", FROZEN),
    ("vectors/pages-ivf/", FROZEN),
    ("signals.bin", WEEKLY),
    ("lookup.sqlite", ROWS),
    ("registry.sqlite", ROWS),
    ("facts.sqlite", ROWS),
    ("pictures.sqlite", ROWS),
    ("text/wiki/", GLOBAL),
    ("vectors/ivf/", GLOBAL),
    ("LICENSES/", IGNORED),
)

# files that repeat the release id: {file name: the keys left out of its identity}
STAMP_FILES = {"release.json": ("built_release",), "ivf.json": ("release",)}

# settings that carry only the release's label (SEM_RELEASE: a consistency check at load, never a result): out of the key
RELEASE_LABEL_SETTINGS = frozenset(("SEARCH_RELEASE_ID",))


class UnclassifiedFile(ValueError):
    """A file of a release manifest that data_classes.CLASSES does not name."""


def class_of(rel: str):
    """The class of a manifest path, or None. The longest matching entry wins."""
    best, hit = -1, None
    for pat, cls in CLASSES:
        if (rel == pat or (pat.endswith("/") and rel.startswith(pat))) and len(pat) > best:
            best, hit = len(pat), cls
    return hit


def stamp_free_sha(path: str, sha256: str) -> str:
    """The sha256 a file contributes to a key: its manifest sha256, except a stamp file, which is hashed without the release id."""
    drop = STAMP_FILES.get(os.path.basename(path))
    if not drop:
        return sha256
    try:
        doc = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        return sha256                          # not readable as the stamp it should be: its own sha, so a change shows
    if not isinstance(doc, dict):
        return sha256
    for k in drop:
        doc.pop(k, None)
    return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def tree_identity(root: str, shas: dict, prefix: str = "") -> str:
    """The key identity of a release folder (prefix "") or of a file or folder inside it, from the manifest's {path: sha256}.
    Frozen and weekly files count by name and content. A rows file counts by its name and class only (its four names never move,
    and a release that lacks one has another shape). A GLOBAL file does not count at all, not even its name: the names of a Tantivy
    folder's segment files change in every daily (a new segment, new delete files), and a name in the key would move every part's key
    for nothing (measured on the real w24 and w25 manifests: 11 names differ, all under text/wiki/). Global data is covered by the sweep's
    'global' mark and the replay, not by the key. Ignored files not at all.
    Raises UnclassifiedFile for a file with no class (nothing is ever silently left out of a key)."""
    pre = prefix.rstrip("/")
    rows = []
    for rel in sorted(shas):
        if pre and not (rel == pre or rel.startswith(pre + "/")):
            continue
        cls = class_of(rel)
        if cls is None:
            raise UnclassifiedFile(f"{rel}: no class in data_classes.CLASSES")
        if cls in (IGNORED, GLOBAL):
            continue
        rows.append([rel, cls, stamp_free_sha(os.path.join(root, rel), shas[rel]) if cls in KEYED else ""])
    return "x:" + hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()[:32]


def classify_manifest(paths) -> dict:
    """{class: [paths]} for a manifest's paths; the unclassified ones under the key None (a test asserts that list is empty)."""
    out: dict = {}
    for p in paths:
        out.setdefault(class_of(p), []).append(p)
    return out
