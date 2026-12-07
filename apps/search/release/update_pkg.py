#!/usr/bin/env python3
"""Build the monthly update package release N -> release N+1 (spec: docs/internal/SEARCH-UPDATE-PACKAGE.md).

    update_pkg.py build OLD_RELEASE_DIR NEW_RELEASE_DIR OUT_PKG_DIR [--level 19] [--no-selftest] [--sign PRIVKEY.pem]
                                                                    [--no-link-from OLD_PATH_PREFIX ...]
    update_pkg.py info  PKG_DIR                      sizes per part (JSON)

Both release dirs are checked against their own manifest.json first. Every file of N+1 becomes one operation:

  link         same sha256 exists in N (under any name): nothing shipped, the client hard-links it
  sqlite-rows  a SQLite file whose schema did not change: the row diff (removed keys, upserted rows) + the FTS5 rowids to
               re-derive; the client patches a copy of N's file in place (no VACUUM). R*Tree/FTS5 pages are never shipped
  ivf-merge    the meaning-search folder: removed page_ids + new codes (the centres do not move); the client rewrites the folder
  blob         everything else (signals.bin, new Tantivy segment files, .del delete bitsets, meta.json, ...), zstd, once per sha256

The package is then APPLIED to a throwaway copy of N and every byte/row compared with N+1 (the self-test; --no-selftest skips it). A
file whose delta does not reproduce N+1 falls back to a whole blob, and the reason is in update.json. Output is deterministic.

update.json also carries `tantivy` (per index folder: segments, deleted docs, how many bytes are new, mode delta | whole | same) and
`ivf` (per meaning-search folder: delta or whole, and how far its fixed centres have drifted); a merged IVF folder past the limits in
update_common.IVF_LIMITS is REFUSED (ivf_build.py --previous re-clusters it instead; --allow-ivf-drift overrides), a re-clustered one
(the centres moved) ships whole and says why.
"""
import argparse
import filecmp
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np  # noqa: E402

import update_common as uc  # noqa: E402


class Timings:
    """Seconds per build step ( 0.1), kept apart from everything the package ships: `build` returns them and writes a sidecar
    `<out>.timings.json` BESIDE the package folder. Nothing in update.json, package.json or the package folder holds a time, so a
    package stays a pure function of its inputs (byte-equal builds) and installs have nothing to read or ignore. `steps` sums a step
    over the files; `files` has the per-file split; `changed_rows` is the day's size, so a step that follows the release instead
    of the change shows up as a time that does not follow it."""

    def __init__(self):
        self.t0 = time.time()
        self.steps, self.files, self.changed_rows = {}, {}, {}

    def add(self, step: str, seconds: float, file: str = None) -> None:
        self.steps[step] = round(self.steps.get(step, 0.0) + seconds, 3)
        if file is not None:
            f = self.files.setdefault(file, {})
            f[step] = round(f.get(step, 0.0) + seconds, 3)

    def run(self, step: str, fn, *a, file: str = None, **kw):
        t = time.time()
        try:
            return fn(*a, **kw)
        finally:
            self.add(step, time.time() - t, file)

    def doc(self) -> dict:
        return {"total_s": round(time.time() - self.t0, 3), "steps": dict(sorted(self.steps.items())),
                "files": {k: dict(sorted(v.items())) for k, v in sorted(self.files.items())}, "changed_rows": dict(sorted(self.changed_rows.items()))}


def load_manifest(rel: str):
    p = os.path.join(rel, "manifest.json")
    try:
        raw = open(p, "rb").read()
        return json.loads(raw), raw
    except (OSError, ValueError) as e:
        raise uc.UpdateError(f"{p}: unreadable ({e})")


def verify_release(rel: str, m: dict, cache: "uc.HashCache" = None, jobs: int = 4) -> None:
    """Every file of the release is there with the manifest's size and sha256. With a hash cache, a file whose (device, inode, size, mtime) the cache
    has seen is not read again (a hard link of yesterday's file is the same key); the rest are hashed `jobs` at a time."""
    paths = []
    for f in m["files"]:
        p = os.path.join(rel, f["path"])
        if not os.path.exists(p) or os.path.getsize(p) != f["bytes"]:
            raise uc.UpdateError(f"{rel}: {f['path']} does not match its manifest (missing, wrong size or sha256) - refusing to build from it")
        paths.append(p)
    got = cache.sha256_many(paths, jobs) if cache else uc.sha256_files(paths, jobs)
    for f, sha in zip(m["files"], got):
        if sha != f["sha256"]:
            raise uc.UpdateError(f"{rel}: {f['path']} does not match its manifest (missing, wrong size or sha256) - refusing to build from it")


def tombstones(old: str, new: str) -> list:
    db = sqlite3.connect(f"file:{new}/registry.sqlite?mode=ro", uri=True)
    db.execute("ATTACH ? AS o", (f"file:{old}/registry.sqlite?mode=ro",))
    lost = [r[0] for r in db.execute("SELECT doc_id FROM o.registry WHERE doc_id NOT IN (SELECT doc_id FROM main.registry) "
                                     "AND doc_id NOT IN (SELECT doc_id FROM main.tombstones)")]
    if lost:
        raise uc.UpdateError(f"{len(lost)} doc_ids left the registry without a tombstone (first: {lost[:3]}): a removed id must be tombstoned, never silently dropped")
    back = [r[0] for r in db.execute("SELECT doc_id FROM main.registry WHERE doc_id IN (SELECT doc_id FROM o.tombstones)")]
    if back:
        raise uc.UpdateError(f"{len(back)} tombstoned doc_ids are live again (first: {back[:3]}): ids are never reused")
    ids = [r[0] for r in db.execute("SELECT doc_id FROM main.tombstones WHERE doc_id NOT IN (SELECT doc_id FROM o.tombstones) ORDER BY doc_id")]
    db.close()
    return ids


def ivf_payload(old: str, new: str, d: str, out: str, release: str, level: int, notes: list, ivf_info: dict, allow_drift: bool = False, threads: int = 0):
    """The IVF delta of folder d (removed ids, new ids, new codes), written under out/ivf, or None (with a note) when the centres
    moved or merging the delta does not reproduce the new folder byte for byte."""
    delta = uc.ivf_delta(os.path.join(old, d), os.path.join(new, d))
    if delta is None:
        nm = json.load(open(os.path.join(new, d, "ivf.json")))
        notes.append(f"{d}: the centres moved or the format differs, the folder is shipped whole"
                     + (f" (re-clustered: {'; '.join(nm['rebuilt_because'])})" if nm.get("rebuilt_because") else ""))
        ivf_info[d] = {"mode": "whole", "why": "centres moved"}
        return None
    removed, added, codes = delta
    tmp = tempfile.mkdtemp(prefix="ivfchk-")
    try:
        uc.ivf_merge(os.path.join(old, d), tmp, removed, added, codes, release)
        bad = [n for n in uc.IVF_FILES if uc.sha256_file(os.path.join(tmp, n)) != uc.sha256_file(os.path.join(new, d, n))]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if bad:
        notes.append(f"{d}: merging the delta does not reproduce {bad} (the new folder was not built by ivf_merge): shipped whole")
        ivf_info[d] = {"mode": "whole", "why": "not built by ivf_merge"}
        return None
    nm = json.load(open(os.path.join(new, d, "ivf.json")))
    drift = uc.ivf_drift(uc.ivf_stats(os.path.join(new, d)), nm.get("trained") or uc.ivf_stats(os.path.join(old, d)), int(nm.get("merges", 1)))
    if drift["rebuild"] and not allow_drift:
        raise uc.UpdateError(f"{d}: the merged meaning-search folder is past the re-cluster limits ({'; '.join(drift['reasons'])}): "
                             "build it with ivf_build.py --previous (it re-clusters), or pass --allow-ivf-drift")
    ivf_info[d] = {"mode": "delta", "drift": drift["metrics"], "past_limits": drift["reasons"]}
    stage = os.path.join(out, "ivf", d.replace("/", "__"))
    os.makedirs(stage, exist_ok=True)
    removed.astype("<i4").tofile(os.path.join(stage, "removed_ids.i32"))
    added.astype("<i4").tofile(os.path.join(stage, "new_ids.i32"))
    codes.astype(np.uint8).tofile(os.path.join(stage, "new_codes.u8"))
    z = 0
    for n in ("removed_ids.i32", "new_ids.i32", "new_codes.u8"):
        z += uc.zst_compress(os.path.join(stage, n), os.path.join(stage, n + ".zst"), level, threads)
        os.remove(os.path.join(stage, n))
    return {"dir": d, "removed_ids": int(len(removed)), "added_ids": int(len(added)), "zbytes": z,
            "payload": "ivf/" + d.replace("/", "__"),
            "base_sha256": {n: uc.sha256_file(os.path.join(old, d, n)) for n in uc.IVF_FILES}}


def tantivy_summary(old: str, new: str, ops: list, mo: dict, mn: dict, notes: list) -> list:
    """Per Tantivy index folder of N+1: how the month's package carries it."""
    seg_ext = (".idx", ".pos", ".term", ".fast", ".fieldnorm", ".store", ".del")
    old_dirs = {os.path.dirname(f["path"]) for f in mo["files"] if os.path.basename(f["path"]) == "meta.json"}
    out = []

    def seginfo(root, d):
        m = json.load(open(os.path.join(root, d, "meta.json")))
        segs = m.get("segments", [])
        return len(segs), sum(s["max_doc"] for s in segs), sum((s.get("deletes") or {}).get("num_deleted_docs", 0) for s in segs)
    for f in sorted(mn["files"], key=lambda f: f["path"]):
        if os.path.basename(f["path"]) != "meta.json":
            continue
        d = os.path.dirname(f["path"])
        mine = [o for o in ops if os.path.dirname(o["path"]) == d and o["path"].endswith(seg_ext)]
        blob = [o for o in mine if o["op"] != "link"]
        s1, n1, dead1 = seginfo(new, d)
        row = {"dir": d, "segments": s1, "docs": n1, "deleted_docs": dead1, "files": len(mine), "new_files": len(blob),
               "new_zbytes": sum(o.get("zbytes", 0) for o in blob), "linked_bytes": sum(o["bytes"] for o in mine if o["op"] == "link")}
        if d not in old_dirs:
            row["mode"] = "new"
        else:
            s0, n0, dead0 = seginfo(old, d)
            row["segments_before"] = s0
            # `.idx/.term/.store` carry the data: a segment of last month kept under another name (a link) = a delta; none = a new index.
            # (An empty `.pos` or a tiny `.fast` can be byte-identical between two unrelated indexes, so they do not count.)
            kept = any(o["op"] == "link" and o["path"].endswith((".idx", ".term", ".store")) for o in mine)
            row["mode"] = "same" if not blob else ("delta" if kept else "whole")
        if row["mode"] == "whole":
            notes.append(f"{d}: the whole index is new ({row['new_zbytes']} bytes zstd): a rebuild or a merge month, not a delta")
        if s1 >= 8:
            # measured in docs/internal/SEARCH-UPDATE-PACKAGE.md section 6. The note ships in update.json, so it names no
            # internal path: hf_dataset's "nothing internal" check refused the 2026-11-24 daily publish over that reference.
            notes.append(f"{d}: {s1} segments: the next commit that adds a segment makes Tantivy merge on its own, and those merged bytes are not "
                         "reproducible (measured); replace or merge on purpose first")
        out.append(row)
    return out


class RowsMismatch(Exception):
    """The change set's rows are not the rows of the old way (--verify-rows). A refusal of the whole build, never "ship whole"."""


def sqlite_job(a: dict) -> dict:
    """One SQLite file of the package: its row diff, the rows file zstd'd, the decision whether the file ships whole instead, and the two content
    hashes. Runs in a worker process of its own (run_sqlite_jobs) or inline. Returns a small dict: no row is held after it returns."""
    old, new, out, p, role, level = a["old"], a["new"], a["out"], a["path"], a["role"], a["level"]
    tm = Timings()
    res = {"path": p, "whole": None, "whole_z": None, "op": None, "base_from_cache": False, "base_content_sha256": None, "content_sha256": None}
    try:
        if a["whole_asked"]:       # asked for (a one-time rewrite of most rows): no row diff, which would hold every changed row in memory
            raise uc.UpdateError("whole: asked for on this update (most rows rewritten)")
        rows_name = "rows/" + p.replace("/", "__") + ".jsonl"
        rows_src = a.get("rows_file")
        if rows_src:               # the daily's writers recorded the changed rows (update_common.ChangeSet): no diff of the two files
            counts = uc.rows_counts(rows_src)
            raw_bytes = os.path.getsize(rows_src)
            if a.get("verify_rows"):
                got = os.path.join(out, rows_name + ".verify")
                d2 = tm.run("verify_rows_diff", uc.sqlite_diff, os.path.join(old, p), os.path.join(new, p), role, os.path.join(new, "registry.sqlite"), narrow=True, file=p)
                uc.write_rows(d2, got)
                same = filecmp.cmp(got, rows_src, shallow=False)
                os.remove(got)
                if not same:
                    diffed = {t: [len(d["removed"]), len(d["upsert"])] for t, d in d2["tables"].items()}
                    raise RowsMismatch(f"{p}: the rows the writers recorded are not the rows of sqlite_diff (tables recorded {counts['tables']}, "
                                       f"diffed {diffed}; fts recorded {counts['fts']}, diffed {({t: len(d['touched']) for t, d in d2['fts'].items()})}): the change set is not exact")
                del d2
            tm.add("rows_from_changes", 0.0, p)
            z = tm.run("rows_compress", uc.zst_compress, rows_src, os.path.join(out, rows_name + ".zst"), level, a["threads"], file=p)
            comp_src, drop = rows_src, False
            changed = sum(r + u for r, u in counts["tables"].values()) + sum(counts["fts"].values())
            tables = {t: {"removed": r, "upserted": u} for t, (r, u) in counts["tables"].items()}
            fts = dict(counts["fts"])
        else:
            diff = tm.run("sqlite_diff", uc.sqlite_diff, os.path.join(old, p), os.path.join(new, p), role, os.path.join(new, "registry.sqlite"), narrow=True, file=p)
            raw_bytes = tm.run("write_rows", uc.write_rows, diff, os.path.join(out, rows_name), file=p)
            z = tm.run("rows_compress", uc.zst_compress, os.path.join(out, rows_name), os.path.join(out, rows_name + ".zst"), level, a["threads"], file=p)
            comp_src, drop = os.path.join(out, rows_name), True
            changed = sum(len(d["removed"]) + len(d["upsert"]) for d in diff["tables"].values()) + sum(len(d["touched"]) for d in diff["fts"].values())
            tables = {t: {"removed": len(d["removed"]), "upserted": len(d["upsert"])} for t, d in diff["tables"].items()}
            fts = {t: len(d["touched"]) for t, d in diff["fts"].items()}
            del diff
        zc = z                      # the diff's size at the level the whole file is compressed at: the two are compared like for like
        if a["whole_level"] != level:
            zc = tm.run("rows_compress_cmp", uc.zst_compress, comp_src, os.path.join(out, rows_name + ".cmp"), a["whole_level"], a["threads"], file=p)
            os.remove(os.path.join(out, rows_name + ".cmp"))
        if drop:
            os.remove(os.path.join(out, rows_name))
        tm.changed_rows[p] = changed
        file_rows = tm.run("count_rows", uc.count_rows, os.path.join(new, p), file=p)
        est_s = uc.estimate_apply_seconds(changed, file_rows)
        # the row diff must beat shipping the file (both zstd'd at the same level): a month that rewrites most rows is a whole file. The file is
        # compressed only when its size could change an answer (update_common.whole_skippable): a normal day never compresses a 7 GB file to learn it is big.
        if uc.whole_skippable(zc, est_s, a["bytes"], a["rows_threshold"], a["apply_limit_s"], a["whole_factor"], a["whole_max_ratio"]):
            tm.add("whole_compress_skipped", 0.0, p)
        else:
            tmpz = os.path.join(out, "blobs", f"{a['sha256']}.zst.{os.getpid()}.part")
            whole_z = tm.run("whole_compress", uc.zst_compress, os.path.join(new, p), tmpz, a["whole_level"], a["threads"], file=p)
            final = os.path.join(out, "blobs", a["sha256"] + ".zst")
            if zc > a["rows_threshold"] * whole_z:
                os.remove(os.path.join(out, rows_name + ".zst"))
                os.replace(tmpz, final)
                res["whole_z"] = whole_z
                raise uc.UpdateError(f"whole: the row diff ({zc} bytes zstd) is more than {a['rows_threshold']:g} x the file ({whole_z} bytes zstd)")
            # cost rule: a diff that is cheap to download but slow to apply is replaced by the file when the file is not much bigger
            if uc.ship_whole_for_cost(est_s, whole_z, zc, a["apply_limit_s"], a["whole_factor"]):
                os.remove(os.path.join(out, rows_name + ".zst"))
                os.replace(tmpz, final)
                res["whole_z"] = whole_z
                raise uc.UpdateError(f"whole: applying the row diff is estimated at {est_s:.0f} s ({changed} changed rows, {file_rows} rows in the file; limit "
                                     f"{a['apply_limit_s']:g} s) and the file is {whole_z / zc:.1f}x the diff's download ({whole_z} vs {zc} bytes zstd; at most {a['whole_factor']:g}x)")
            os.remove(tmpz)
    except uc.UpdateError as e:
        res["whole"] = str(e).removeprefix("whole: ")
        res["timings"] = tm.doc()
        return res
    base_c = a["base_content_sha256"]
    res["base_from_cache"] = bool(base_c)
    if not base_c:
        base_c = tm.run("base_content_hash", uc.sqlite_content_sha256, os.path.join(old, p), file=p)
    new_c = a["content_sha256"] or tm.run("content_hash", uc.sqlite_content_sha256, os.path.join(new, p), file=p)
    res["base_content_sha256"], res["content_sha256"] = base_c, new_c
    res["op"] = {"rows": rows_name + ".zst", "rows_format": uc.ROWS_FORMAT, "zbytes": z, "raw_bytes": raw_bytes, "role": role, "est_apply_s": round(est_s, 1),
                 "changed_rows": changed, "file_rows": file_rows, "base_content_sha256": base_c, "content_sha256": new_c, "tables": tables, "fts": fts}
    res["timings"] = tm.doc()
    return res


def run_sqlite_jobs(jobs_args: list, jobs: int) -> list:
    """The results of sqlite_job for each args dict, in order. jobs <= 1 runs them here; more run one subprocess per file (this script's `_sqlite-job`:
    subprocess and not multiprocessing, so a caller that is `python -` works), at most `jobs` at a time."""
    if jobs <= 1 or len(jobs_args) <= 1:
        return [sqlite_job(a) for a in jobs_args]
    from concurrent.futures import ThreadPoolExecutor

    def one(a):
        pr = subprocess.run([sys.executable, os.path.abspath(__file__), "_sqlite-job"], input=json.dumps(a), capture_output=True, text=True)
        try:
            r = json.loads(pr.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise uc.UpdateError(f"{a['path']}: its worker process died (exit {pr.returncode}): {pr.stderr[-300:]}")
        if "error" in r:
            if r["error"].startswith("RowsMismatch: "):
                raise RowsMismatch(r["error"][len("RowsMismatch: "):])
            raise uc.UpdateError(f"{a['path']}: {r['error']}")
        return r
    with ThreadPoolExecutor(max_workers=min(jobs, len(jobs_args))) as ex:
        return list(ex.map(one, jobs_args))


def default_jobs() -> int:
    return max(1, min(3, os.cpu_count() or 1))


def build(old: str, new: str, out: str, level: int = 19, selftest: bool = True, sign: str = None, rows_threshold: float = 0.5,
          allow_ivf_drift: bool = False, apply_limit_s: float = None, whole_factor: float = None, no_link_from=(), whole_sqlite=(),
          hash_cache: str = None, jobs: int = None, full_selftest: bool = False, whole_max_ratio: float = None, whole_level: int = 10,
          threads: int = 0, rows_from: str = None, verify_rows: bool = True) -> dict:
    """hash_cache: a JSON file (update_common.HashCache) that remembers file hashes by stat key and content hashes by file sha256, so a daily never
    reads an unchanged 19 GB release again; it is rewritten at the end. jobs: SQLite worker processes (default min(3, cores)).
    level: the zstd level of the ROW files (small: 19). whole_level: the level of everything shipped whole (blobs, new index files, whole SQLite
    files, meaning-search payloads), default 10; on a 162 MiB file level 10 took 6.9 s against 142 s at 19 on one thread, for 17% more bytes.
    threads: zstd threads (0 = all cores); the bytes do not depend on it.
    rows_from: a folder the daily's writers filled (update_common.ChangeSet.finalize: changes.json and rows/*.jsonl): a SQLite file it vouches for is
    packaged from those rows and not diffed ( 2.2). verify_rows (default ON until the owner turns it off): also run sqlite_diff for such a file
    and refuse the build when the two rows files differ by one byte.
    full_selftest: the self-test re-hashes every file the package links and both sides of every SQLite file, as before 2.3."""
    tm = Timings()
    jobs = default_jobs() if jobs is None else max(1, int(jobs))
    cache = uc.HashCache(hash_cache) if hash_cache else None
    changes = uc.load_changes(rows_from, old, new) if rows_from else {}
    base_known = set()                       # SQLite files whose base content hash came from the cache (the self-test need not re-prove it)
    apply_limit_s = uc.APPLY_LIMIT_S if apply_limit_s is None else apply_limit_s
    whole_factor = uc.WHOLE_MAX_FACTOR if whole_factor is None else whole_factor
    old, new, out = os.path.abspath(old), os.path.abspath(new), os.path.abspath(out)
    mo, rawo = load_manifest(old)
    mn, rawn = load_manifest(new)
    for m in (mo, mn):
        if not isinstance(m.get("format"), int) or not m.get("release"):
            raise uc.UpdateError("a manifest without an integer format and a release id")
    if mo["format"] != mn["format"]:
        raise uc.UpdateError(f"release format {mo['format']} -> {mn['format']}: that is a full release, not an update")
    if mo["release"] == mn["release"]:
        raise uc.UpdateError("old and new are the same release id")
    tm.run("verify_release_old", verify_release, old, mo, cache, jobs + 1)
    tm.run("verify_release_new", verify_release, new, mn, cache, jobs + 1)
    if os.path.exists(out):
        raise uc.UpdateError(f"{out} exists: a package is never built on top of another")
    os.makedirs(os.path.join(out, "blobs"))
    os.makedirs(os.path.join(out, "rows"))
    by_sha = {}
    for f in sorted(mo["files"], key=lambda f: f["path"]):
        # --no-link-from: an old path the package must not name (a folder renamed so its old name is no longer published):
        # its files ship as blobs instead of being copied from the installed release
        if not any(f["path"] == x or f["path"].startswith(x.rstrip("/") + "/") for x in no_link_from):
            by_sha.setdefault(f["sha256"], f["path"])
    old_paths = {f["path"]: f for f in mo["files"]}
    ivf_dirs = sorted({os.path.dirname(f["path"]) for f in mn["files"] if os.path.basename(f["path"]) == "ivf.json"})
    ivf_ok, notes, ivf_info = {}, [], {}
    for d in ivf_dirs:
        if os.path.exists(os.path.join(old, d, "ivf.json")):
            ivf_ok[d] = tm.run("ivf_payload", ivf_payload, old, new, d, out, mn["release"], whole_level, notes, ivf_info, allow_ivf_drift, threads, file=d)
    ops, blobs = [], {}
    pending_sqlite = []

    def add_blob(sha, src_path, why=None):
        if sha not in blobs:
            z = os.path.join(out, "blobs", sha + ".zst")
            blobs[sha] = tm.run("blob_compress", uc.zst_compress, src_path, z, whole_level, threads, file=os.path.relpath(src_path, new))
        return {"blob": f"blobs/{sha}.zst", "zbytes": blobs[sha]}

    for f in sorted(mn["files"], key=lambda f: f["path"]):
        p, sha = f["path"], f["sha256"]
        base = {"path": p, "sha256": sha, "bytes": f["bytes"], "licence": f.get("licence")}
        if sha in by_sha:
            ops.append(dict(base, op="link", from_path=by_sha[sha]))
        elif p.endswith(".sqlite") and p in old_paths:
            pending_sqlite.append((p, f))
        elif os.path.dirname(p) in ivf_ok and ivf_ok[os.path.dirname(p)] is not None and os.path.basename(p) in uc.IVF_FILES:
            ops.append(dict(base, op="ivf-merge", dir=os.path.dirname(p), ivf=ivf_ok[os.path.dirname(p)]))
        else:
            ops.append(dict(base, op="blob", **add_blob(sha, os.path.join(new, p))))
    # SQLite files: one worker PROCESS per file (they read only the two releases' files, so they are independent: the lookup's FTS5 re-derive
    # reads the registry's old and new FILES, not the registry's result). The ops are put together afterwards in the old order, registry first.
    pending_sqlite.sort(key=lambda x: (x[0] != "registry.sqlite", x[0]))
    jobs_args = []
    for p, f in pending_sqlite:
        cached_base = cache.content_get(old_paths[p]["sha256"]) if cache and p in old_paths else None
        jobs_args.append({"old": old, "new": new, "out": out, "path": p, "role": os.path.basename(p)[:-len(".sqlite")], "sha256": f["sha256"], "bytes": f["bytes"],
                          "level": level, "whole_level": whole_level, "threads": threads, "rows_threshold": rows_threshold, "apply_limit_s": apply_limit_s, "whole_factor": whole_factor,
                          "whole_max_ratio": whole_max_ratio, "whole_asked": p in whole_sqlite, "rows_file": changes.get(p), "verify_rows": verify_rows,
                          "base_content_sha256": cached_base, "content_sha256": cache.content_get(f["sha256"]) if cache else None})
    results = run_sqlite_jobs(jobs_args, jobs)
    for (p, f), r in zip(pending_sqlite, results):
        base = {"path": p, "sha256": f["sha256"], "bytes": f["bytes"], "licence": f.get("licence")}
        for step, sec in r["timings"]["steps"].items():
            tm.add(step, sec)
        for fp, steps in r["timings"]["files"].items():
            for step, sec in steps.items():
                tm.files.setdefault(fp, {})[step] = round(tm.files.get(fp, {}).get(step, 0.0) + sec, 3)
        tm.changed_rows.update(r["timings"]["changed_rows"])
        if r["whole_z"]:
            blobs[f["sha256"]] = r["whole_z"]
        if r["whole"]:
            notes.append(f"{p}: shipped whole ({r['whole']})")
            ops.append(dict(base, op="blob", why=r["whole"], **add_blob(f["sha256"], os.path.join(new, p))))
            continue
        if cache:
            old_sha = old_paths[p]["sha256"] if p in old_paths else None
            if old_sha and r["base_content_sha256"]:
                cache.content_put(old_sha, r["base_content_sha256"])
            cache.content_put(f["sha256"], r["content_sha256"])
        ops.append(dict(base, op="sqlite-rows", **r["op"]))
        if r["base_from_cache"]:
            base_known.add(p)
    tomb = tm.run("tombstones", tombstones, old, new)
    tomb_doc = {"from_release": mo["release"], "to_release": mn["release"], "count": len(tomb), "doc_ids": tomb}
    tb = json.dumps(tomb_doc, separators=(",", ":")).encode()
    open(os.path.join(out, "tombstones.json"), "wb").write(tb)
    shutil.copyfile(os.path.join(new, "manifest.json"), os.path.join(out, "manifest.json"))
    if os.path.exists(os.path.join(new, "manifest.json.sig")):
        shutil.copyfile(os.path.join(new, "manifest.json.sig"), os.path.join(out, "manifest.json.sig"))
    upd = {"format": uc.UPDATE_FORMAT, "from_release": mo["release"], "to_release": mn["release"],
           "from_manifest_sha256": uc.sha256_bytes(rawo), "to_manifest_sha256": uc.sha256_bytes(rawn),
           "release_format": mn["format"],
           "requires": {"release_format": mn["format"], "tantivy": mn.get("engine", {}).get("tantivy"),
                        "registry_layout": mn.get("engine", {}).get("registry", {}).get("layout"),
                        "ivf_format": uc.IVF_FORMAT, "signals_magic": "LOSIGNL1"},
           "tombstones": {"count": len(tomb), "sha256": uc.sha256_bytes(tb)},
           "files": ops, "notes": notes, "tantivy": tm.run("tantivy_summary", tantivy_summary, old, new, ops, mo, mn, notes), "ivf": ivf_info}
    body = json.dumps(upd, indent=1, sort_keys=True).encode()
    open(os.path.join(out, "update.json"), "wb").write(body)
    if sign:
        import release_sign as rs
        if rs.is_remote(sign):                           # the signer box signs; no key is read here
            sig = rs.sign_remote(sign, body)
        else:
            from cryptography.hazmat.primitives import serialization
            sig = serialization.load_pem_private_key(open(sign, "rb").read(), password=None).sign(body)
        open(os.path.join(out, "update.json.sig"), "wb").write(sig)
    if selftest:
        tm.run("selftest_total", selftest_apply, old, new, out, mn, tm, full_selftest, frozenset(base_known), mo)
    if cache:
        cache.save()
    res = info(out)
    res["timings"] = tm.doc()
    with open(out + ".timings.json", "w", encoding="utf-8", newline="\n") as f:     # beside the package, never in it
        json.dump(res["timings"], f, indent=1, sort_keys=True)
        f.write("\n")
    return res


def _record_verified(cur_dir: str, mo: dict) -> None:
    """Write the release's .verified.json (update_apply's record of files whose sha256 was proved, trusted while size, mtime and inode are unchanged) for
    the self-test's throwaway copy of OLD: verify_release proved every one of these files a moment ago, and the copy's files are hard links of them."""
    import update_apply as ua
    rec = {}
    for f in mo["files"]:
        st = os.stat(os.path.join(cur_dir, f["path"]))
        rec[f["path"]] = [st.st_size, st.st_mtime_ns, st.st_ino, f["sha256"]]
    path = os.path.join(cur_dir, ua.VERIFIED)
    if os.path.lexists(path):          # may be a hard link to the old release's own record: replace it, never write through it
        os.remove(path)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump({"format": "logout-verified/1", "release": mo["release"], "files": rec}, fh, sort_keys=True)


def selftest_apply(old: str, new: str, pkg: str, mn: dict, tm: Timings = None, full: bool = False, base_known=frozenset(), mo: dict = None) -> None:
    """Apply the package to a throwaway copy of OLD (hard links) and check the result against NEW.
    Fast (default 2.3): the copy carries a record that every OLD file was just proved, so apply does not hash the files it links; a SQLite file
    whose base content hash came from the cache is not re-hashed as a base; the result is checked where the package wrote something: a blob or merged
    IVF file by sha256 against the manifest, a linked file by being the very file of OLD (same inode), and a SQLite file by apply's own check of its
    patched content against the content hash the build took from NEW (a whole-file SQLite blob by its sha256, which is byte equality).
    full=True: everything as before 2.3: nothing trusted, every file of NEW compared by sha256 (SQLite by content hash, both sides recomputed)."""
    import update_apply as ua
    tm = tm or Timings()
    base = tempfile.mkdtemp(prefix="pkgchk-")
    try:
        tm.run("selftest_adopt", ua.adopt, base, old)
        if not full and mo is not None:
            _record_verified(os.path.join(base, "releases", mo["release"]), mo)
        tm.run("selftest_apply", ua.apply, base, pkg, insecure_no_signature=True, base_content_known=() if full else base_known)
        res = os.path.join(base, "current")
        ops = {o["path"]: o for o in json.load(open(os.path.join(pkg, "update.json")))["files"]}
        t = time.time()
        for f in mn["files"]:
            a, b = os.path.join(res, f["path"]), os.path.join(new, f["path"])
            op = ops[f["path"]]
            if full:
                if f["path"].endswith(".sqlite"):
                    if uc.sqlite_content_sha256(a) != uc.sqlite_content_sha256(b):
                        raise uc.UpdateError(f"self-test: {f['path']} differs in content from the new release")
                elif uc.sha256_file(a) != f["sha256"]:
                    raise uc.UpdateError(f"self-test: {f['path']} differs from the new release")
            elif op["op"] == "link":
                same = os.path.samefile(a, os.path.join(old, op["from_path"])) if os.path.exists(os.path.join(old, op["from_path"])) else False
                if not same and uc.sha256_file(a) != f["sha256"]:        # a copy (no hard links here): the file must still be the manifest's bytes
                    raise uc.UpdateError(f"self-test: {f['path']} differs from the new release")
            elif op["op"] == "sqlite-rows":
                if not op.get("content_sha256"):
                    raise uc.UpdateError(f"self-test: {f['path']} has no content hash in update.json")
            elif uc.sha256_file(a) != f["sha256"]:
                raise uc.UpdateError(f"self-test: {f['path']} differs from the new release")
        tm.add("selftest_compare", time.time() - t)
    finally:
        shutil.rmtree(base, ignore_errors=True)


def build_by_install(old: str, pkg: str, base: str, pubkey: str = None, jobs: int = None) -> str:
    """The release folder of `pkg`'s release made the way an install makes it ( I1): `old` is adopted into the install directory `base` (hard links)
    and the package is applied with update_apply.apply, nothing trusted but what apply itself checks. Returns the folder base/releases/<to>. Its
    manifest.json is the install's LOCAL one (SQLite files patched in place differ in bytes from the published ones: their content hash is what counts),
    manifest.published.json is the package's own. Not a copy of a release the writers made: use compare_releases to see that they agree."""
    import update_apply as ua
    ua.adopt(base, old)
    res = ua.apply(base, pkg, pubkey=pubkey, insecure_no_signature=pubkey is None, jobs=jobs)
    return os.path.join(base, "releases", res["release"])


def compare_releases(applied: str, writer: str, cache: "uc.HashCache" = None) -> list:
    """What differs between a release built by installing (build_by_install) and the folder the writers made: the published manifest byte for byte, every
    non-SQLite file by sha256, every SQLite file by content hash (patched in place, so its bytes may differ). [] means they agree."""
    problems = []
    try:
        pub = open(os.path.join(applied, "manifest.published.json"), "rb").read()
        mw = open(os.path.join(writer, "manifest.json"), "rb").read()
    except OSError as e:
        return [f"manifest unreadable: {e}"]
    if pub != mw:
        problems.append("the published manifest differs from the writers' manifest.json")
    m = json.loads(mw)
    for f in m["files"]:
        a, b = os.path.join(applied, f["path"]), os.path.join(writer, f["path"])
        if not os.path.exists(a):
            problems.append(f"{f['path']}: missing from the installed release")
        elif f["path"].endswith(".sqlite"):
            if uc.sqlite_content_sha256(a) != uc.sqlite_content_sha256(b):
                problems.append(f"{f['path']}: content differs")
        else:
            for side, pth in (("installed", a), ("writers'", b)):
                if (cache.sha256(pth) if cache else uc.sha256_file(pth)) != f["sha256"]:
                    problems.append(f"{f['path']}: the {side} file's sha256 differs from the manifest")
    return problems


def info(pkg: str) -> dict:
    upd = json.load(open(os.path.join(pkg, "update.json")))
    parts = {"blobs": 0, "rows": 0, "ivf": 0, "meta": 0}
    for d, _, fs in os.walk(pkg):
        for f in fs:
            p = os.path.join(d, f)
            rel = os.path.relpath(p, pkg)
            k = rel.split("/")[0] if rel.split("/")[0] in parts else "meta"
            parts[k] += os.path.getsize(p)
    by_op = {}
    for o in upd["files"]:
        by_op.setdefault(o["op"], {"files": 0, "release_bytes": 0})
        by_op[o["op"]]["files"] += 1
        by_op[o["op"]]["release_bytes"] += o["bytes"]
    return {"from": upd["from_release"], "to": upd["to_release"], "package_bytes": sum(parts.values()), "parts": parts, "by_op": by_op,
            "tombstones": upd["tombstones"]["count"], "notes": upd["notes"],
            "release_bytes": sum(o["bytes"] for o in upd["files"])}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    b = sp.add_parser("build")
    b.add_argument("old")
    b.add_argument("new")
    b.add_argument("out")
    b.add_argument("--level", type=int, default=19, help="zstd level of the row files (small; default 19)")
    b.add_argument("--whole-level", type=int, default=10, help="zstd level of every file shipped whole: blobs, new index files, whole SQLite files (default 10)")
    b.add_argument("--threads", type=int, default=0, help="zstd threads (default 0 = all cores; the bytes do not depend on it)")
    b.add_argument("--no-selftest", action="store_true")
    b.add_argument("--sign")
    b.add_argument("--rows-threshold", type=float, default=0.5,
                   help="ship a SQLite file as a row diff only when the zstd'd diff is at most this share of the zstd'd file (default 0.5)")
    b.add_argument("--allow-ivf-drift", action="store_true",
                   help="ship a merged meaning-search folder even though its centres have drifted past update_common.IVF_LIMITS")
    b.add_argument("--apply-limit-s", type=float, default=None,
                   help=f"ship a SQLite file whole when applying its row diff is estimated above this many seconds (default {uc.APPLY_LIMIT_S:g}) ...")
    b.add_argument("--whole-factor", type=float, default=None,
                   help=f"... and the whole file is at most this many times the diff's zstd bytes (default {uc.WHOLE_MAX_FACTOR:g})")
    b.add_argument("--no-link-from", action="append", default=[], metavar="OLD_PATH_PREFIX",
                   help="never copy a file from this path (or folder) of the old release: ship it in the package, so update.json does not name it")
    b.add_argument("--whole-sqlite", action="append", default=[], metavar="PATH",
                   help="ship this SQLite file (release path, e.g. lookup.sqlite) whole, without computing a row diff")
    b.add_argument("--hash-cache", metavar="FILE", help="remember file hashes (by device, inode, size, mtime) and content hashes (by the file's sha256) here, so a daily "
                   "does not read an unchanged release again (update_common.HashCache)")
    b.add_argument("--jobs", type=int, default=None, help="SQLite worker processes (default min(3, cores))")
    b.add_argument("--full-selftest", action="store_true", help="the self-test trusts nothing: re-hash every linked file and both sides of every SQLite file")
    b.add_argument("--whole-max-ratio", type=float, default=None,
                   help=f"a whole file is assumed never to compress better than this (default {uc.WHOLE_MAX_RATIO:g}); a day whose diff cannot reach the 'ship whole' rules at that bound is not compressed whole")
    b.add_argument("--rows-from", metavar="DIR", help="the daily's change set (the folder wiki_daily.py wrote: changes.json and rows/): the SQLite files it vouches for "
                   "are packaged from the rows the writers recorded instead of a diff of the two files")
    b.add_argument("--no-verify-rows", action="store_true", help="with --rows-from: do NOT also run sqlite_diff and compare (the owner's switch, after 14 days of equal packages)")
    b.add_argument("--affected", metavar="FILE", help="release_delta.py affected --hashes-out: the names this update may change, as hashes; "
                   "shipped as affected.bin so an install keeps its stored lists and answers for every other name")
    i = sp.add_parser("info")
    i.add_argument("pkg")
    ib = sp.add_parser("install-build", help="make the release folder of a package by installing it on a clone of the old release ( I1)")
    ib.add_argument("old")
    ib.add_argument("pkg")
    ib.add_argument("base", help="a new directory: the install tree (releases/<id>) is made in it")
    ib.add_argument("--compare", metavar="WRITER_RELEASE", help="then compare with the release the writers made; exit 2 on any difference")
    ib.add_argument("--pubkey", help="verify the package's signature (default: unsigned, for a package this machine just built)")
    sp.add_parser("_sqlite-job")                           # internal: one SQLite file's job, args as JSON on stdin (run_sqlite_jobs)
    a = ap.parse_args()
    if a.cmd == "install-build":
        try:
            os.makedirs(a.base, exist_ok=True)
            d = build_by_install(a.old, a.pkg, a.base, a.pubkey)
            bad = compare_releases(d, os.path.abspath(a.compare)) if a.compare else []
        except uc.UpdateError as e:
            print(f"update_pkg: REFUSED: {e}", file=sys.stderr)
            sys.exit(2)
        print(json.dumps({"release_dir": d, "differences": bad}, sort_keys=True))
        sys.exit(2 if bad else 0)
    if a.cmd == "_sqlite-job":
        try:
            print(json.dumps(sqlite_job(json.loads(sys.stdin.read()))))
        except Exception as e:  # noqa: BLE001 - reported to the parent as one line
            print(json.dumps({"error": f"{type(e).__name__}: {e}"[:600]}))
        return
    try:
        r = build(a.old, a.new, a.out, a.level, not a.no_selftest, a.sign, a.rows_threshold, a.allow_ivf_drift,
                  a.apply_limit_s, a.whole_factor, a.no_link_from, tuple(a.whole_sqlite), a.hash_cache, a.jobs, a.full_selftest,
                  a.whole_max_ratio, a.whole_level, a.threads, a.rows_from, not a.no_verify_rows) if a.cmd == "build" else info(a.pkg)
        if a.cmd == "build" and a.affected:
            shutil.copyfile(a.affected, os.path.join(os.path.abspath(a.out), "affected.bin"))
    except (uc.UpdateError, RowsMismatch) as e:
        print(f"update_pkg: REFUSED: {e}", file=sys.stderr)
        sys.exit(2)
    print(json.dumps(r, sort_keys=True))


if __name__ == "__main__":
    main()
