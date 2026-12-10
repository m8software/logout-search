#!/usr/bin/env python3
"""Re-base the daily chain onto a new full release: the one command, there was none.

    rebase_daily.py check --root ROOT --release DIR     what would be refused, and why (changes nothing)
    rebase_daily.py apply --root ROOT --release DIR     check, then move ROOT/current to DIR (atomic) and record it

ROOT is the daily job's folder (twin/wiki-daily.sh: current -> the newest release, last-day, state.sqlite, lock, built.tsv).
The next day's build takes `current` as its previous release, so after `apply` the daily chain continues on DIR with no
other step: its id is DIR's id with the day appended (proto-...-rc17-w20261126), the state and last-day stay as they are.

That is only true when the full release holds the Wikipedia content the state describes, so the check refuses unless
  * DIR is a different release from `current`, on the same filesystem (a daily release hard-links what did not change),
  * its registry has the same wiki rows (ids, titles) as `current`'s and reuses no id of the old tombstones (regdiff),
  * its text/wiki and vectors/ivf files are the very files of `current`'s manifest (sha256), except the release stamps,
  * it passes the data checks of every release (data_checks.py: sqlguard, release check); free pages are passed only in a
    table that is `current`'s very file (the daily job's secure_delete vouches for it),
  * no daily build holds ROOT/lock now.
The lookup file's article cards are NOT compared (they come from the build tables of the full build): build the full release
from tables exported after the day `current` ends, or accept that the first daily after the rebase rewrites the cards it touches.

`apply` appends one line to ROOT/rebased.tsv: new id, old id, last-day, UTC time. Exit 0 ok, 1 refused, 2 bad arguments.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
STAMPED = ("release.json", "ivf.json")        # the files a re-stamp changes: the release id is inside them
CHAINED = ("text/wiki/", "vectors/ivf/")      # the parts a daily release moves and a full release reuses


def manifest(rel: str) -> dict:
    return json.load(open(os.path.join(rel, "manifest.json"), encoding="utf-8"))


def problems_for(root: str, rel: str) -> tuple[list[str], dict]:
    problems: list[str] = []
    info: dict = {}
    cur_link = os.path.join(root, "current")
    if not os.path.islink(cur_link):
        return [f"{cur_link} is not a link to the newest release: not a daily root"], info
    head = os.path.realpath(cur_link)
    rel = os.path.realpath(rel)
    info.update(head=head, release=rel)
    for p in (head, rel):
        if not os.path.isfile(os.path.join(p, "manifest.json")):
            problems.append(f"{p}: no manifest.json")
    if problems:
        return problems, info
    mh, mr = manifest(head), manifest(rel)
    info.update(head_id=mh["release"], release_id=mr["release"])
    if rel == head or mh["release"] == mr["release"]:
        problems.append(f"{rel} is the release `current` already points at ({mh['release']})")
    if os.stat(head).st_dev != os.stat(rel).st_dev:
        problems.append(f"{rel} is on another filesystem than {head}: the next daily release hard-links against it and would copy 13 GB")
    last_day = open(os.path.join(root, "last-day")).read().strip() if os.path.isfile(os.path.join(root, "last-day")) else ""
    info["last_day"] = last_day
    if not last_day:
        problems.append(f"{root}/last-day is missing: the chain's state is unknown")
    # the Wikipedia content: registry rows, then the very files of the two indexes
    import regdiff
    reg_h, reg_r = os.path.join(head, "registry.sqlite"), os.path.join(rel, "registry.sqlite")
    if os.path.isfile(reg_h) and os.path.isfile(reg_r):
        out, rd = regdiff.diff(reg_h, reg_r, ["wiki"])
        info["wiki_rows"] = out["types"].get("wiki")
        problems += [f"registry: {x}" for x in rd]
    else:
        problems.append("registry.sqlite is missing from one of the two releases")
    fh = {f["path"]: f for f in mh.get("files", [])}
    fr = {f["path"]: f for f in mr.get("files", [])}
    for pre in CHAINED:
        a = {p: f for p, f in fh.items() if p.startswith(pre) and os.path.basename(p) not in STAMPED}
        b = {p: f for p, f in fr.items() if p.startswith(pre) and os.path.basename(p) not in STAMPED}
        if not a or not b:
            problems.append(f"{pre}: no files in the manifest of {'current' if not a else 'the new release'}")
        for p in sorted(set(a) | set(b)):
            if p not in a or p not in b:
                problems.append(f"{p}: only in {'the new release' if p in b else 'current'}")
            elif a[p].get("sha256") != b[p].get("sha256") or a[p].get("bytes") != b[p].get("bytes"):
                problems.append(f"{p}: differs from current's file (the new release holds other Wikipedia content than the state describes)")
    import data_checks
    dc = data_checks.run(rel, None, ())
    # A table that is `current`'s very file (the same sha256: base_from_daily.py links it) may hold free pages: the daily job
    # applies its row changes in place with secure_delete on and no VACUUM, so the pages are zeroed, and the daily's own data
    # checks pass them for that reason (data_checks.run allow_free_pages). Any other file must have none, as in every full release.
    same = {p for p in fr if p in fh and fr[p].get("sha256") and fr[p].get("sha256") == fh[p].get("sha256")}
    for x in dc["problems"]:
        parts = x.split(": ", 1)
        name = parts[0][len("sqlguard "):] if parts[0].startswith("sqlguard ") else None
        if name in same and len(parts) == 2 and parts[1].startswith("freelist_count"):
            info.setdefault("free_pages_as_current", []).append(name)
            continue
        problems.append(f"data checks: {x}")
    return problems, info


def apply(root: str, rel: str) -> tuple[list[str], dict]:
    lock = open(os.path.join(root, "lock"), "a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return [f"{root}/lock is held: a daily build is running; run this when it has finished"], {}
    try:
        problems, info = problems_for(root, rel)
        if problems:
            return problems, info
        new = os.path.realpath(rel)
        tmp = os.path.join(root, "current.rebase")
        if os.path.lexists(tmp):
            os.remove(tmp)
        os.symlink(new, tmp)
        os.replace(tmp, os.path.join(root, "current"))
        with open(os.path.join(root, "rebased.tsv"), "a", encoding="utf-8") as f:
            f.write(f"{info['release_id']}\t{info['head_id']}\t{info['last_day']}\t{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n")
        return [], info
    finally:
        lock.close()


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=("check", "apply"))
    ap.add_argument("--root", required=True)
    ap.add_argument("--release", required=True)
    a = ap.parse_args(argv)
    problems, info = apply(a.root, a.release) if a.cmd == "apply" else problems_for(a.root, a.release)
    print(json.dumps({"stage": f"rebase-{a.cmd}", "ok": not problems, "problems": problems, **info}, sort_keys=True))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
