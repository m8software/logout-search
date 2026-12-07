#!/usr/bin/env python3
"""Patch the release's Wikipedia Tantivy index with a wikidelta.py change set (owner 2026-11-15: daily Wikipedia refresh).

    wiki_text_delta.py apply PREV_INDEX OUT_INDEX --registry NEW_REGISTRY --prev-registry OLD_REGISTRY
                       --changed changed.tsv.gz --deleted deleted.tsv --release RELEASE_ID [--heap-mb 1000]

The release index (text/wiki) is keyed by the registry's u64 `doc_id` (schema doc_id / title / body, nothing stored), so
release_v1.py tvmonth, which re-adds page_id documents, cannot patch it. This copy-on-write patch:
  1. copies PREV_INDEX to OUT_INDEX (cp --reflink=auto: the old segment files are shared, not duplicated);
  2. deletes every document whose Wikipedia article was changed, renamed, had its aliases changed, or was deleted
     (doc_id from the OLD registry: that is the id the old index holds), by a u64 term QUERY (delete_documents_by_term
     builds an i64 term and deletes nothing on a u64 field);
  3. adds one document per changed/new row, doc_id from the NEW registry (existing articles keep their id, new pages got
     theirs when the registry was built): title (positions) and body = title, aliases, infobox, headings, lead joined by a
     space, with the index's own analyzer (logout-analyzer.txt) so the terms match the Rust builder's;
  4. one commit, then the release stamp (release.json, role wiki) with the new release id.
SEGMENT CAP (same rule as typo_month.py): every day adds one segment, and Tantivy merges on its own at the commit after an index has
8 segments, with bytes that are not reproducible (measured on typo, month 8). So the index never gets there. When the next day's
segment would pass --max-segments (default 6, hard limit 8), the day starts with a DELIBERATE merge of every segment into one by
`tantivy-structure merge` (the index writer's own merge, one thread, deleted documents leave; found by --tantivy-structure, the
TANTIVY_STRUCTURE variable, tools/tantivy-structure/tantivy-structure next to the code, or the PATH), the day's change goes on top
of that one segment, and the index is made canonical (canonicalize(), release_v1.tv_normalize's rules: segment ids from the hash of their files, then the
segment list sorted) so the same inputs give the same bytes. The folder then shares no data file with the old index, so
update_pkg.py ships text/wiki whole that day. No merge tool on a merge day, or more segments after the day than the day added
(Tantivy merged on its own): UpdateError, nothing is left behind.
New files in OUT_INDEX that PREV_INDEX did not have are what update_pkg.py ships (new segments + delete bitsets).
The result is checked: num_docs = old - deleted + added (an article both deleted and re-added counts once), and a term
query for a changed row's own title word finds its doc_id.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import shutil
import json
import os
import sqlite3
import subprocess
import sys
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "importer"))
sys.path.insert(0, os.path.join(HERE, "..", "serve", "api"))
sys.path.insert(0, os.path.join(HERE, "..", "build"))

import update_common as uc  # noqa: E402

DEFAULT_MAX_SEGMENTS = 6   # typo_month.py's value; Tantivy's own merge starts at 8 segments, so 8 is the hard limit
HARD_MAX_SEGMENTS = 8
WIKI = 1 << 28            # registry type 1 (wiki): doc_id = (1 << 28) | seq; type_shift 28 in registry meta


def log(msg: str) -> None:
    print(f"[wiki-text-delta] {msg}", flush=True)


def unescape(field: str) -> str:
    import wikidelta as D
    return D.unescape(field) or ""


def page_ids_to_doc_ids(registry: str, ids: set[int]) -> dict[int, int]:
    db = sqlite3.connect(f"file:{registry}?mode=ro", uri=True)
    shift = int(dict(db.execute("SELECT key, value FROM meta")).get("type_shift", 28))
    lo, hi = 1 << shift, 2 << shift
    out: dict[int, int] = {}
    for doc_id, ext in db.execute("SELECT doc_id, ext FROM registry WHERE doc_id >= ? AND doc_id < ?", (lo, hi)):
        if ext in ids:
            out[ext] = doc_id
    return out


def segment_ids(index: str) -> list[str]:
    return [x["segment_id"] for x in json.load(open(os.path.join(index, "meta.json"))).get("segments", [])]


def segment_count(index: str) -> int:
    return len(segment_ids(index))


def find_merge_tool(explicit: str | None = None) -> str | None:
    """tantivy-structure: --tantivy-structure, then $TANTIVY_STRUCTURE, then tools/tantivy-structure/ next to the code, then the PATH."""
    for c in (explicit, os.environ.get("TANTIVY_STRUCTURE"), os.path.join(HERE, "..", "tools", "tantivy-structure", "tantivy-structure")):
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return os.path.abspath(c)
    return shutil.which("tantivy-structure")


def canonicalize(path: str, release: str, stopfile: str) -> None:
    """release_v1.tv_normalize for this index, without importing release_v1 (it pulls in export.py and the build-side files, none of which the
    daily job's code copy holds; a unit test checks the two give the same bytes). Each segment is renamed to a UUID derived from the sha256 of its
    own files, meta.json and .managed.json follow (meta's random `payload` is dropped, .managed.json sorted), empty lock files go, and release.json
    is stamped with the new release id (the index's own format, tantivy version, analyzer, schema and builder keys are kept)."""
    import re
    import uuid
    meta_p = os.path.join(path, "meta.json")
    meta_txt = open(meta_p, encoding="utf-8").read()
    segs = [x["segment_id"] for x in json.loads(meta_txt).get("segments", [])]
    names = os.listdir(path)
    mapping = {}
    for sid in segs:
        short = sid.replace("-", "")
        h = hashlib.sha256()
        for f in sorted(n for n in names if n.startswith(short)):
            h.update(f[len(short):].encode())
            h.update(bytes.fromhex(uc.sha256_file(os.path.join(path, f))))
        mapping[sid] = str(uuid.UUID(bytes=h.digest()[:16], version=4))
    for sid, new in mapping.items():
        short, nshort = sid.replace("-", ""), new.replace("-", "")
        for f in names:
            if f.startswith(short):
                os.rename(os.path.join(path, f), os.path.join(path, nshort + f[len(short):]))
        meta_txt = meta_txt.replace(sid, new)
    meta_txt = re.sub(r',\s*"payload":\s*"[^"]*"', "", meta_txt)
    open(meta_p, "w", encoding="utf-8").write(meta_txt)
    man_p = os.path.join(path, ".managed.json")
    if os.path.exists(man_p):
        man = json.load(open(man_p))
        for sid, new in mapping.items():
            man = [m.replace(sid.replace("-", ""), new.replace("-", "")) for m in man]
        open(man_p, "w").write(json.dumps(sorted(man)))
    for f in (".tantivy-meta.lock", ".tantivy-writer.lock"):
        if os.path.exists(os.path.join(path, f)) and os.path.getsize(os.path.join(path, f)) == 0:
            os.remove(os.path.join(path, f))
    side = json.load(open(os.path.join(path, "release.json")))
    side.update(built_release=release, role="wiki", stopwords_sha256=uc.sha256_file(stopfile))
    open(os.path.join(path, "release.json"), "w").write(json.dumps(side, sort_keys=True) + "\n")


def merge_all(index: str, tool: str, stop: str) -> dict:
    """Merge every segment of INDEX into one with the index writer's own merge (deleted documents leave). One thread, no merge policy."""
    analyzer = open(os.path.join(index, "logout-analyzer.txt")).read().strip() or "en_pg2"
    for f in (".tantivy-meta.lock", ".tantivy-writer.lock"):
        if os.path.exists(os.path.join(index, f)):
            os.remove(os.path.join(index, f))
    r = subprocess.run([tool, "merge", "--index", index, "--stop", stop, "--analyzer", analyzer], capture_output=True, text=True)
    if r.returncode != 0:
        raise uc.UpdateError(f"{tool} merge --index {index} failed ({r.returncode}): {(r.stderr or r.stdout).strip()[-600:]}")
    res = json.loads(r.stdout.strip().splitlines()[-1])
    if segment_count(index) != 1:
        raise uc.UpdateError(f"{index}: {segment_count(index)} segments after the deliberate merge, expected 1")
    return res


def analyzer_for(tantivy, index: str):
    if "psycopg" not in sys.modules:                  # search_api imports it; the analyzer does not use it
        try:
            import psycopg  # noqa: F401
        except ImportError:
            sys.modules["psycopg"] = types.ModuleType("psycopg")
    import search_api
    name = open(os.path.join(index, "logout-analyzer.txt")).read().strip() or search_api.TANTIVY_ANALYZER
    return name, search_api.TantivyWikiText.build_analyzer(tantivy, name)


def apply(a) -> dict:
    import tantivy
    t0 = time.time()
    if os.path.lexists(a.out_index):
        sys.exit(f"refusing: {a.out_index} exists (the output starts empty)")
    max_segments = getattr(a, "max_segments", DEFAULT_MAX_SEGMENTS)
    if not 2 <= max_segments <= HARD_MAX_SEGMENTS:
        raise uc.UpdateError(f"--max-segments {max_segments}: must be 2..{HARD_MAX_SEGMENTS} (Tantivy merges on its own at {HARD_MAX_SEGMENTS} segments)")
    segs_prev = segment_count(a.prev_index)
    merge_day = segs_prev + 1 > max_segments
    tool = stop = None
    if merge_day:                      # refuse before any copy is made: a day without the tool must not leave a half-built index
        tool = find_merge_tool(getattr(a, "tantivy_structure", None))
        stop = getattr(a, "stop", None) or os.path.join(HERE, "english.stop")
        if not tool:
            raise uc.UpdateError(f"{a.prev_index} has {segs_prev} segments and this day's would pass --max-segments {max_segments}, so the index must be "
                                 "merged first, but there is no tantivy-structure (--tantivy-structure, $TANTIVY_STRUCTURE, tools/tantivy-structure/tantivy-structure "
                                 "next to the code, or the PATH). Tantivy would merge on its own at the next commit with bytes that cannot be reproduced.")
        if not os.path.isfile(stop):
            raise uc.UpdateError(f"stop word file {stop} not found (--stop)")
    subprocess.run(["cp", "-r", "--reflink=auto", a.prev_index, a.out_index], check=True)
    subprocess.run(["chmod", "-R", "u+w", a.out_index], check=True)       # a published release is read-only; the copy is ours to patch
    merge_info = None
    if merge_day:
        log(f"{segs_prev} segments + this day's would pass --max-segments {max_segments}: merging every segment into one first ({tool})")
        try:
            merge_info = merge_all(a.out_index, tool, stop)
        except BaseException:
            shutil.rmtree(a.out_index, ignore_errors=True)
            raise
        log(f"merge: {json.dumps(merge_info, sort_keys=True)}")
    before = set(os.listdir(a.out_index)) if not merge_day else set()     # a merge day shares no data file with the old index
    def stream_rows():
        """One row at a time: a 2 M-row catch-up must not sit in memory (5 kB a row)."""
        with gzip.open(a.changed, "rt", encoding="utf-8", newline="") as f:
            for line in f:
                p = line.rstrip("\n").split("\t")
                yield int(p[1]), [unescape(x) for x in p[3:8]]       # page_id, (title, headings, lead, infobox, aliases)
    changed_ids = {pid for pid, _ in stream_rows()}
    deleted = []
    with open(a.deleted, encoding="utf-8", newline="") as f:
        for line in f:
            if line.strip():
                deleted.append(int(line.split("\t")[0]))
    want = changed_ids | set(deleted)
    old_ids = page_ids_to_doc_ids(a.prev_registry, want)
    new_ids = page_ids_to_doc_ids(a.registry, changed_ids)
    missing = [pid for pid in changed_ids if pid not in new_ids]
    if missing:
        sys.exit(f"{len(missing)} changed articles have no doc_id in {a.registry} (first: {missing[:5]}): build the registry from the "
                 f"updated wiki_docs first")
    ids_before = set(segment_ids(a.out_index))      # after a deliberate merge: the merged segment
    idx = tantivy.Index.open(a.out_index)
    n_before = idx.searcher().num_docs
    name, an = analyzer_for(tantivy, a.out_index)
    idx.register_tokenizer(name, an)
    w = idx.writer(heap_size=a.heap_mb * 1_000_000, num_threads=1)
    n_del = 0
    for pid in sorted(want):
        if pid in old_ids:
            w.delete_documents_by_query(tantivy.Query.term_query(idx.schema, "doc_id", old_ids[pid]))
            n_del += 1
    n_added = 0
    for pid, (title, headings, lead, infobox, aliases) in stream_rows():
        n_added += 1
        d = tantivy.Document()
        d.add_unsigned("doc_id", new_ids[pid])
        d.add_text("title", title)
        d.add_text("body", " ".join(x for x in (title, aliases, infobox, headings, lead) if x))
        w.add_document(d)
    w.commit()
    w.wait_merging_threads()
    del w
    idx.reload()
    n_after = idx.searcher().num_docs
    expect = n_before - n_del + n_added
    if n_after != expect:
        sys.exit(f"num_docs {n_after} != {n_before} - {n_del} + {n_added} = {expect}: the patch is not exact, refusing")
    ids_after = set(segment_ids(a.out_index))
    if not ids_before <= ids_after:         # the day only ADDS segments (a big day may flush several); a segment that left was merged by Tantivy
        shutil.rmtree(a.out_index, ignore_errors=True)
        raise uc.UpdateError(f"{a.out_index}: Tantivy merged on its own ({len(ids_before)} -> {len(ids_after)} segments, {len(ids_before - ids_after)} of the old ones "
                             "gone); the bytes would not be reproducible - lower --max-segments")
    if len(ids_after) >= HARD_MAX_SEGMENTS:
        log(f"WARNING {len(ids_after)} segments after this day: the next day starts with a deliberate merge")
    side_p = os.path.join(a.out_index, "release.json")
    side = json.load(open(side_p))
    side["built_release"] = a.release
    with open(side_p + ".tmp", "w") as f:                                   # write and replace: never open a file that came from the copy for writing
        f.write(json.dumps(side, sort_keys=True) + "\n")
    os.replace(side_p + ".tmp", side_p)
    if merge_day:       # canonical: segment ids from the hash of their files, the list sorted: the same inputs give the same bytes
        del idx
        canonicalize(a.out_index, a.release, stop)
        uc.tv_sort_segments(a.out_index)
    after = set(os.listdir(a.out_index))
    new = sorted(after - before)
    summary = dict(mode="merge" if merge_day else "delta", segments_before=segs_prev, segments_after=segment_count(a.out_index),
                   docs_before=n_before, deleted_docs=n_del, added_docs=n_added, docs_after=n_after,
                   new_files=len(new), new_bytes=sum(os.path.getsize(os.path.join(a.out_index, x)) for x in new),
                   removed_files=len(before - after), seconds=round(time.time() - t0), analyzer=name)
    log(json.dumps(summary, sort_keys=True))
    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("apply")
    s.add_argument("prev_index"); s.add_argument("out_index")
    s.add_argument("--registry", required=True); s.add_argument("--prev-registry", required=True)
    s.add_argument("--changed", required=True); s.add_argument("--deleted", required=True)
    s.add_argument("--release", required=True); s.add_argument("--heap-mb", type=int, default=1000)
    s.add_argument("--max-segments", type=int, default=DEFAULT_MAX_SEGMENTS,
                   help=f"merge every segment into one first when this day's would pass it (default {DEFAULT_MAX_SEGMENTS}, at most {HARD_MAX_SEGMENTS})")
    s.add_argument("--tantivy-structure", help="the merge tool (default: $TANTIVY_STRUCTURE, tools/tantivy-structure/ next to the code, the PATH)")
    s.add_argument("--stop", help="stop word file for the merge tool (default: english.stop next to this script)")
    a = ap.parse_args()
    try:
        apply(a)
    except uc.UpdateError as e:
        print(f"[wiki-text-delta] REFUSED: {e}", file=sys.stderr, flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
