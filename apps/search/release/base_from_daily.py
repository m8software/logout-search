#!/usr/bin/env python3
"""A new FULL release that is the newest daily release with a few files replaced, added or left out.

    base_from_daily.py build --from DIR --release-id ID --out DIR [--set PATH=SOURCE ...] [--drop PATH ...] [--key KEY]
    base_from_daily.py plan  --from DIR --release-id ID          [--set PATH=SOURCE ...] [--drop PATH ...]      (changes nothing)

Why it exists (2026-12-09): a daily release may change its own text, vector and table files and nothing else; the signer
refuses any other change (release_sign._check_daily), on purpose. A file outside those, the reranker model for one, can
only change in a full release, and the full build (data_build.py full) rebuilds every table for hours to change nothing.
The program that loads models/rerank-turbo/model.onnx could not start on any published release, because each daily carried
the int8 file of the release it continues. This makes the full release that carries the change and nothing else:

  * every file the daily's manifest lists is hard-linked (no second copy; --out must be on the daily's filesystem),
  * a --drop PATH is left out, a --set PATH=SOURCE is copied in (replacing a listed file or adding one),
  * the small files that name their release (release.json of each Tantivy folder, ivf.json of each vector folder) are
    written again with the new id, as wiki_daily.py does for what it carries; the SQLite files and signals.bin keep the
    stamp they have, as in every daily release,
  * the manifest is the daily's with the new id, the new file list and from_release null; a linked file keeps the
    sha256 the daily's manifest gives it, a new or re-stamped file is hashed,
  * then the release is checked as assemble.py checks its own (release_check with every sha256 read from disk and
    fp32_reranker=True), and signed when --key is given (`signer:CONF` = the signer box; a full release is an attended kind).

The Wikipedia content is the daily's own, so `rebase_daily.py check --root ROOT --release OUT` passes and `apply` moves the
daily chain onto it: the next daily is <ID>-w<day>. Refused, with nothing left at --out: an id that reads as a daily
(-wYYYYMMDD), an --out that exists, another filesystem, a --drop or --set that changes one of the daily's own files
(text/wiki, vectors/ivf, the tables: that is a daily's work), a listed file missing from the folder, any failure of the check.
Exit 0 built (or planned), 1 refused, 2 bad arguments.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..", "installer")]
import hf_dataset as hd  # noqa: E402
import release_check as rc  # noqa: E402
import release_sign as rs  # noqa: E402


STAMPS = {"release.json": ("built_release", None), "ivf.json": ("release", 1)}     # file name -> (key, json indent), as wiki_daily.SIDECARS


class Refused(Exception):
    pass


def sha256_file(p: str) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def licence_for(path: str, listed: dict) -> str:
    """A file the daily did not list is under the licence of the files beside it (its folder's), as wiki_daily._licence_for
    has it for a model file. A folder with no listed file, or with more than one licence, has no answer: refused."""
    d = path.rsplit("/", 1)[0] + "/" if "/" in path else ""
    got = sorted({f.get("licence") for p, f in listed.items() if f.get("licence") and (p.startswith(d) if d else "/" not in p)})
    if len(got) != 1:
        raise Refused(f"{path}: the files beside it carry {len(got)} licences ({', '.join(got) or 'none'}): no licence to give it")
    return got[0]


def daily_own(path: str) -> bool:
    """A file a daily release may change itself (the signer's rule): not this tool's to touch."""
    return path.startswith(tuple(rs.DAILY_MUTABLE_PREFIXES)) or path in rs.DAILY_MUTABLE_FILES


def plan(src: str, rid: str, sets: dict, drops: list) -> dict:
    if rs.DAILY_RE.match(rid):
        raise Refused(f"{rid} reads as a daily release (-wYYYYMMDD): a full release has its own id")
    try:
        m = json.load(open(os.path.join(src, "manifest.json"), encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Refused(f"{src}: no readable manifest.json ({e})")
    if m.get("release") == rid:
        raise Refused(f"{rid} is the id of the release at {src}")
    listed = {f["path"]: f for f in m.get("files") or []}
    for p in list(sets) + list(drops):
        if p.startswith("/") or ".." in p.split("/") or p in ("manifest.json", "manifest.json.sig") or p.endswith(".lock"):
            raise Refused(f"{p!r} is not a path inside a release")
        if daily_own(p):
            raise Refused(f"{p} is one of a daily release's own files: the daily job changes it, not this tool")
        if os.path.basename(p) in STAMPS:
            raise Refused(f"{p} names its release: it is written here, not given")
    for p in drops:
        if p not in listed:
            raise Refused(f"--drop {p}: the release does not list it")
        if p in sets:
            raise Refused(f"{p} is both dropped and set")
    for p, s in sets.items():
        if not os.path.isfile(s):
            raise Refused(f"--set {p}={s}: no such file")
        if p not in listed:
            licence_for(p, listed)                              # refuses here, before anything is made
    keep = sorted(p for p in listed if p not in drops and p not in sets)
    return {"manifest": m, "listed": listed, "link": keep, "restamp": [p for p in keep if os.path.basename(p) in STAMPS],
            "set": dict(sorted(sets.items())), "drop": sorted(drops), "from": m.get("release"), "release": rid}


def build(src: str, rid: str, out: str, sets: dict, drops: list, key: str | None = None, pubkey: str | None = None) -> dict:
    src = os.path.realpath(src)
    pl = plan(src, rid, sets, drops)
    if os.path.lexists(out):
        raise Refused(f"{out} exists already")
    parent = os.path.dirname(os.path.abspath(out))
    if not os.path.isdir(parent) or os.stat(parent).st_dev != os.stat(src).st_dev:
        raise Refused(f"{out} must be in a folder on the filesystem of {src}: its files are hard links")
    work = os.path.abspath(out) + ".building"
    if os.path.lexists(work):
        raise Refused(f"{work} exists already: another build, or one cut short (look at it, then remove it)")
    os.makedirs(work)
    try:
        entries = {}
        for p in pl["link"]:
            a, b = os.path.join(src, *p.split("/")), os.path.join(work, *p.split("/"))
            if not os.path.isfile(a) or os.path.getsize(a) != pl["listed"][p].get("bytes"):
                raise Refused(f"{a}: missing, or not the size the manifest gives")
            os.makedirs(os.path.dirname(b), exist_ok=True)
            os.link(a, b)
            entries[p] = dict(pl["listed"][p])
        for p in pl["restamp"]:                                # a NEW file: the daily's own is never written through the link
            b = os.path.join(work, *p.split("/"))
            k, indent = STAMPS[os.path.basename(p)]
            j = json.load(open(b, encoding="utf-8"))
            j[k] = rid
            with open(b + ".tmp", "w", encoding="utf-8") as f:
                f.write(json.dumps(j, indent=indent, sort_keys=True) + "\n")
            os.replace(b + ".tmp", b)
            entries[p].update(bytes=os.path.getsize(b), sha256=sha256_file(b))
        for p, s in pl["set"].items():                          # a copy: the source is another job's file
            b = os.path.join(work, *p.split("/"))
            os.makedirs(os.path.dirname(b), exist_ok=True)
            shutil.copyfile(s, b)
            os.chmod(b, 0o444)
            entries[p] = {"path": p, "bytes": os.path.getsize(b), "sha256": sha256_file(b),
                          "licence": pl["listed"].get(p, {}).get("licence") or licence_for(p, pl["listed"])}
        m = dict(pl["manifest"])
        m.pop("transport", None)
        m.update(release=rid, from_release=None, created=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                 files=[entries[p] for p in sorted(entries)], total_bytes=sum(f["bytes"] for f in entries.values()))
        body = json.dumps(m, indent=1, sort_keys=True).encode()
        with open(os.path.join(work, "manifest.json"), "wb") as f:
            f.write(body)
        errs = rc.check_release(work, pubkey=None, hashes=True, fp32_reranker=True)        # reads every file: a linked file that changed since the daily's manifest is caught here
        if errs:
            raise Refused("the release check refuses it: " + "; ".join(errs[:5]))
        if key:
            sig = hd.sign(key, body)
            with open(os.path.join(work, "manifest.json.sig"), "wb") as f:
                f.write(sig)
            if pubkey:
                errs = rc.check_release(work, pubkey=pubkey, hashes=False, fp32_reranker=True)
                if errs:
                    raise Refused("the signed release does not verify: " + "; ".join(errs[:5]))
        os.rename(work, out)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)                 # only ever the folder made above
        raise
    return {"release": rid, "from": pl["from"], "dir": os.path.abspath(out), "files": len(entries), "linked": len(pl["link"]) - len(pl["restamp"]),
            "restamped": pl["restamp"], "set": sorted(pl["set"]), "dropped": pl["drop"], "total_bytes": m["total_bytes"], "signed": bool(key)}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=("build", "plan"))
    ap.add_argument("--from", dest="src", required=True, help="the daily release's folder (the daily root's `current`)")
    ap.add_argument("--release-id", required=True)
    ap.add_argument("--out")
    ap.add_argument("--set", action="append", default=[], metavar="PATH=SOURCE")
    ap.add_argument("--drop", action="append", default=[], metavar="PATH")
    ap.add_argument("--key", help="sign the manifest: a PEM key, or signer:CONF")
    ap.add_argument("--pubkey", help="with --key: verify the signature with this key before the folder is given its name")
    a = ap.parse_args(argv)
    sets = {}
    for s in a.set:
        p, eq, f = s.partition("=")
        if not eq or not p or not f:
            ap.error(f"--set {s!r}: write PATH=SOURCE")
        sets[p] = f
    try:
        if a.cmd == "plan":
            pl = plan(os.path.realpath(a.src), a.release_id, sets, a.drop)
            print(json.dumps({"stage": "base-plan", "ok": True, "from": pl["from"], "release": pl["release"], "linked": len(pl["link"]) - len(pl["restamp"]),
                              "restamped": pl["restamp"], "set": pl["set"], "dropped": pl["drop"]}, sort_keys=True))
            return 0
        if not a.out:
            ap.error("build needs --out")
        print(json.dumps({"stage": "base-build", "ok": True, **build(a.src, a.release_id, a.out, sets, a.drop, a.key, a.pubkey)}, sort_keys=True))
        return 0
    except Refused as e:
        print(json.dumps({"stage": f"base-{a.cmd}", "ok": False, "refused": str(e)}, sort_keys=True))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
