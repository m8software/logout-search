#!/usr/bin/env python3
"""release publish: the one command that sends a data release, a daily release or the lists to the dataset.

    publish.py run full  --old OLD --new NEW --pub PUB --out OUT --channel beta|stable --key KEY --repo ORG/NAME
                         [--prev-stage DIR] [--store FILE --old-id ID | --no-answers-reason "<text>"] [--upload --token-file F]
    publish.py run daily --old OLD --new NEW        --out OUT --stage-dir DIR --pkg PKG ...   (the release the daily job built; its package)
    publish.py run lists --store FILE --out OUT --release ID --fits ID... --allow FILE --channel ... --key KEY --repo ...
    publish.py send      --stage-dir DIR --channel ... --repo ... --token-file F [--owned-stage DIR ...]   (upload a staged release)

It replaces the hand checklist, release/data-update-publish.sh and the body of twin/wiki-daily-publish.sh (both are thin
callers now) and carries the lists too. The order, the same for every kind:

  1. PREFLIGHT, in the first minutes, before any long step. Every check runs and every fault is reported; one fault stops:
       code      the code copy is whole (serve/api/engine-files.txt through engine-files.sh, and the publisher's own tools)
       answers   the hop will carry its answers (affected.bin), or --no-answers-reason names why not (logged, alerted)
       acceptance  daily only: --acceptance FILE says this release passed daily_acceptance.py (flagged searches and the fixed
                 2,000-name diff under their thresholds), or --no-acceptance-reason names why not (logged, alerted)
       signer    the signer will accept this change set (release_sign.py's own rule, evaluated here), and the key is usable
       disk      room for the delta, the package and the stage
       names     every file name the Hub takes (no glob characters, path and name length, binary files it would refuse)
       words     no internal word in anything the release says about itself (release_check.INTERNAL_WORDS), nor in --note text
       rows      no row of any SQLite file points at an article the registry has tombstoned
     The whole preflight has a time budget (--preflight-budget, default 240 s): a check that has not finished by then FAILS.
  2. delta, affected answers, package, package self-test (update_pkg's), stage, `hf_dataset.py check`, the compatibility
     check (lists run it for real; a data release has no worker yet, and the record says so), upload.
  3. Upload ALWAYS names its channel (beta = our boxes, stable = everyone). Without --upload a run stops after a dry-run plan.

A hop carries its answers or is refused: the package folder of the hop must hold `affected.bin` (installer/install.py
read_affected: the magic LOAFF1 and the 8-byte name hashes release_delta.py `affected --hashes-out` writes), listed in the
staged package.json. The one way around is --no-answers-reason "<text>".

Never deletes a path it did not write: the upload may remove only the paths an earlier staged release wrote (--owned-stage,
the previous stage), never lists/ or addons/ or anything unknown; a folder this command removes at the start of a run is one
whose marker file (<folder>.publish-run) a run of this command wrote.

Stdlib only plus the sibling release tools; a failed step prints what it did and exits 2 (refused) or 1 (the step failed).
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(HERE, "..", "installer"), HERE):
    sys.path.insert(0, _p)

CHANNELS = ("beta", "stable")
BUDGET_S = 240.0                       # the whole preflight; the planted-fault test asks for under five minutes
CHECK_BUDGET_S = 150.0                 # one check
AFFECTED_MAGIC = b"LOAFF1\n"           # = installer/install.py AFFECTED_MAGIC (read_affected is used for the real parse)
# what the publisher itself runs, relative to the code copy (the engine's own files come from serve/api/engine-files.txt)
TOOLS_DATA = ("release/daily_acceptance.py", "release/update_pkg.py", "release/update_apply.py", "release/update_common.py", "release/hf_dataset.py",
              "release/release_check.py", "release/release_sign.py", "release/registry_idents.py", "installer/install.py",
              "twin/release_delta.py", "serve/api/provenance.py")
TOOLS_LISTS = ("release/publish.py", "release/lists_build.py", "release/hf_dataset.py", "release/release_sign.py",
               "release/release_check.py", "release/registry_idents.py", "installer/install.py",
               "tools/compat_check.py", "tools/compat_worker.py")
# the Hub's own .gitattributes template keeps these as binary (LFS/Xet) files; hf_dataset.BINARY_PATTERNS is what upload adds
HUB_BINARY = ("*.7z", "*.arrow", "*.bin", "*.bz2", "*.ckpt", "*.ftz", "*.gz", "*.h5", "*.joblib", "*.lz4", "*.mlmodel", "*.model",
              "*.msgpack", "*.npy", "*.npz", "*.onnx", "*.ot", "*.parquet", "*.pb", "*.pickle", "*.pkl", "*.pt", "*.pth", "*.rar",
              "*.safetensors", "*.tar", "*.tar.*", "*.tflite", "*.tgz", "*.wasm", "*.xz", "*.zip", "*.zst", "*tfevents*")
PLAIN_GIT_MAX = 10 << 20               # the Hub sends a file over 10 MB as LFS/Xet whatever its name; below that, a binary one needs a pattern
PATH_MAX, NAME_MAX = 1000, 255
FLOOR_FREE = 1 << 30


class Refused(Exception):
    """A check or a step says no. Exit 2."""


class StepFailed(Exception):
    """A tool the run called failed. Exit 1."""


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%SZ', time.gmtime())} publish: {msg}", file=sys.stderr, flush=True)


# ================================================================================================ run context
class Run:
    def __init__(self, a):
        self.a = a
        self.t0 = time.monotonic()
        self.steps: list = []
        # beside the run folder, not in it: the run folder is cleared only by a marked run
        base = a.stage_dir if a.cmd == "send" else getattr(a, "out", None)
        self.alerts_path = a.alert_file or (os.path.abspath(base).rstrip("/") + ".alerts.jsonl" if base else None)
        self.tools = {}
        for kv in getattr(a, "tool", None) or []:
            k, _, v = kv.partition("=")
            self.tools[k] = v

    def tool(self, name: str) -> str:
        return self.tools.get(name) or {"release_delta.py": os.path.join(HERE, "..", "twin", "release_delta.py")}.get(name) or os.path.join(HERE, name)

    def call(self, name: str, *args: str) -> str:
        """Run a release tool: its stderr goes to ours as it is written (an hours-long build shows in the job log), its stdout is returned."""
        import collections
        import tempfile
        cmd = [sys.executable, self.tool(name), *args]
        t = time.monotonic()
        tail = collections.deque(maxlen=40)
        with tempfile.TemporaryFile("w+") as so:
            p = subprocess.Popen(cmd, stdout=so, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
            for line in p.stderr:
                sys.stderr.write(line)
                sys.stderr.flush()
                tail.append(line.rstrip("\n"))
            rc = p.wait()
            so.seek(0)
            out = so.read()
        self.steps.append({"step": name + " " + (args[0] if args else ""), "rc": rc, "seconds": round(time.monotonic() - t, 1)})
        last = next((ln for ln in reversed(tail) if ln.strip()), "") or (out.strip().splitlines() or [""])[-1]
        if rc == 2:
            raise Refused(f"{name} refused: {last[:300] or 'no reason given'}")
        if rc != 0:
            raise StepFailed(f"{name} {args[0] if args else ''} failed (exit {rc}): {' | '.join(list(tail)[-3:])[-300:]}")
        return out

    def alert(self, subject: str, body: str) -> None:
        log(f"ALERT: {subject}: {body}")
        if self.alerts_path:
            os.makedirs(os.path.dirname(os.path.abspath(self.alerts_path)), exist_ok=True)
            with open(self.alerts_path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "subject": subject, "body": body}) + "\n")


# ================================================================================================ ownership of what this command writes
def mark(path: str) -> None:
    with open(path.rstrip("/") + ".publish-run", "w", encoding="utf-8") as f:
        f.write(json.dumps({"pid": os.getpid(), "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}) + "\n")


def clear_own(path: str) -> None:
    """Remove `path` only when a run of this command marked it. An unmarked folder is somebody else's: refuse."""
    if not os.path.lexists(path):
        return
    if not os.path.exists(path.rstrip("/") + ".publish-run"):
        raise Refused(f"{path} exists and was not written by this command (no {os.path.basename(path)}.publish-run beside it): not touching it")
    shutil.rmtree(path) if os.path.isdir(path) and not os.path.islink(path) else os.unlink(path)
    os.unlink(path.rstrip("/") + ".publish-run")


# ================================================================================================ the checks
def read_manifest(d: str) -> dict:
    try:
        return json.load(open(os.path.join(d, "manifest.json"), encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Refused(f"{d}/manifest.json is unreadable: {e}")


def changed_files(new: dict, old: dict | None) -> list:
    """Manifest entries of `new` that are not byte-identical to `old`'s (all of them without an old release)."""
    o = {f["path"]: f.get("sha256") for f in (old or {}).get("files", [])}
    return [f for f in new["files"] if o.get(f["path"]) != f.get("sha256")]


def engine_files(code: str) -> list:
    api = os.path.join(code, "serve", "api")
    sh, txt = os.path.join(api, "engine-files.sh"), os.path.join(api, "engine-files.txt")
    if not os.path.isfile(txt):
        raise Refused(f"{txt} is missing: the code copy has no list of the engine's files")
    if shutil.which("bash") and os.path.isfile(sh):
        p = subprocess.run(["bash", sh, "list"], capture_output=True, text=True)
        if p.returncode == 0 and p.stdout.strip():
            return p.stdout.split()
    return [ln.split()[0] for ln in open(txt, encoding="utf-8") if ln.strip() and not ln.lstrip().startswith("#")]


def check_code(r: Run, ctx: dict) -> str:
    code = r.a.code_dir
    miss = []
    api = os.path.join(code, "serve", "api")
    listed = [] if r.a.cmd_kind == "lists" else engine_files(code)       # the lists tree has no engine: only its own tools
    miss += [f"serve/api/{f}" for f in listed if not os.path.exists(os.path.join(api, f))]
    miss += [t for t in (TOOLS_LISTS if r.a.cmd_kind == "lists" else TOOLS_DATA) if not os.path.exists(os.path.join(code, t))]
    if miss:
        raise Refused(f"the code copy {code} is incomplete, {len(miss)} missing (first: {miss[:5]}): refresh it before any build (rc16 lost 2.5 h to one)")
    return f"{len(listed)} engine files and the publisher's tools are there"


def hop_affected(pkg_dir: str):
    import install as inst
    return inst.read_affected(os.path.join(pkg_dir, "affected.bin")) if os.path.isfile(os.path.join(pkg_dir, "affected.bin")) else None


def check_answers(r: Run, ctx: dict) -> str:
    a = r.a
    if a.cmd_kind == "lists":
        return "not applicable (lists are the answers)"
    if a.no_answers_reason:
        return "skipped: --no-answers-reason given (alerted when the run starts)"
    if a.pkg and os.path.isdir(a.pkg) and hop_affected(a.pkg) is not None:
        return f"the package already holds a valid affected.bin ({len(hop_affected(a.pkg))} names)"
    if not a.store or not a.old_id:
        raise Refused("this hop would carry no answers: pass --store FILE --old-id ID (the finished-answers store of the old release) so the "
                      "package gets affected.bin, or --no-answers-reason \"<text>\" (logged and alerted)")
    if not os.path.isfile(a.store):
        raise Refused(f"--store {a.store} is not a file: the affected answers cannot be computed")
    try:
        db = sqlite3.connect(f"file:{a.store}?mode=ro", uri=True)
        n = db.execute("SELECT 1 FROM finished WHERE release = ? LIMIT 1", (a.old_id,)).fetchone()
        db.close()
    except sqlite3.Error as e:
        raise Refused(f"--store {a.store} cannot be read as a finished-answers store ({e})")
    if not n:
        raise Refused(f"the store {a.store} holds no finished answer of release {a.old_id!r}: an affected.bin made from it would vouch for nothing "
                      "(point --old-id at the release the store holds answers for, or pass --no-answers-reason)")
    return f"affected.bin will be computed from {a.store} (old release {a.old_id}, it holds answers)"


def check_acceptance(r: Run, ctx: dict) -> str:
    """A daily release goes to beta only with its acceptance (release/daily_acceptance.py): the flagged searches and the fixed
    2,000-name diff as numbers under their thresholds, in a file made for this release. The one way around is a reason, alerted."""
    a = r.a
    if a.cmd_kind != "daily":
        return "not applicable (a full release has its builder's gates and accept-testbox.sh; the lists are the answers)"
    if a.no_acceptance_reason:
        return "skipped: --no-acceptance-reason given (alerted when the run starts)"
    if not a.acceptance:
        raise Refused("a daily release needs its acceptance: pass --acceptance FILE (daily_acceptance.py run ... --out FILE), or "
                      "--no-acceptance-reason \"<text>\" (logged and alerted)")
    import daily_acceptance as da
    errs = da.require(a.acceptance, ctx["new_doc"]["release"])
    if errs:
        raise Refused("; ".join(errs))
    res = json.load(open(a.acceptance, encoding="utf-8"))
    return (f"passed: {res['flagged']['failed']} of {res['flagged']['checked']} flagged searches moved, {res['diff']['pct']} % of "
            f"{res['diff']['compared']} fixed names differ (limit {res['diff']['limit_pct']} %{', provisional' if res.get('provisional') else ''}); "
            f"smoke: {res['smoke']['asked']} names asked, {len(res['smoke']['server_errors'])} server errors")


def local_signer_rule(a, new_doc: dict, old_doc: dict | None, kind_wanted: str, parent_doc: dict | None = None) -> str:
    import release_sign as rs
    try:
        kind = rs.classify(json.dumps(new_doc).encode())
    except rs.SignerError as e:
        raise Refused(f"the signer would not classify this manifest: {e}")
    if kind != kind_wanted:
        raise Refused(f"the release id {new_doc.get('release')!r} is a {kind!r} release for the signer, but this is a {kind_wanted!r} run")
    s = rs.Signer.__new__(rs.Signer)                     # the rule only; the signer's own state (who it signed before) is on its box
    s.cfg = json.load(open(a.signer_config, encoding="utf-8")) if a.signer_config else {}
    try:
        if kind == "release-daily":
            m = rs.DAILY_RE.match(str(new_doc["release"]))
            # daily ids do not chain: -w<day> continues the FULL release in front of it, and the signer compares against that one
            parent_doc = parent_doc or (old_doc if old_doc and old_doc.get("release") == m.group("parent") else None)
            if parent_doc is None or parent_doc.get("release") != m.group("parent"):
                raise rs.SignerError(f"the daily release continues the full release {m.group('parent')!r}: pass --parent (its folder or manifest.json); "
                                     f"--old is {None if old_doc is None else old_doc.get('release')!r}")
            s._check_daily(new_doc, parent_doc)
        elif kind == "release":
            if new_doc.get("from_release") is not None:
                raise rs.SignerError("a full release has from_release null")
            if s.cfg.get("ids", {}).get("release"):
                s._glob("release", new_doc.get("release"), "release id")
    except rs.SignerError as e:
        raise Refused(f"the signer would refuse this change set: {e}")
    return kind


def check_signer(r: Run, ctx: dict) -> str:
    import release_sign as rs
    a = r.a
    if rs.is_remote(a.key):
        try:
            rs.load_conf(a.key)
        except rs.SignerError as e:
            raise Refused(f"the signer config is not usable: {e}")
        how = "signer config ok"
    elif os.path.isfile(a.key or ""):
        how = "key file present"
    else:
        raise Refused(f"--key {a.key!r} is neither a PEM file nor signer:CONF")
    if a.cmd_kind == "lists":
        return how + "; the lists manifest is checked against the signer's rule once built"
    kind = local_signer_rule(a, ctx["new_doc"], ctx["old_doc"], "release-daily" if a.cmd_kind == "daily" else "release", ctx.get("parent_doc"))
    return f"{how}; the signer's rule for a {kind} release accepts this change set (what the signer signed before is checked on its box)"


def free_bytes(path: str) -> int:
    while path and not os.path.exists(path):
        path = os.path.dirname(path)
    return shutil.disk_usage(path or ".").free


def dir_bytes(d: str) -> int:
    return sum(os.path.getsize(os.path.join(dp, f)) for dp, _, fs in os.walk(d) for f in fs if os.path.isfile(os.path.join(dp, f))) if os.path.isdir(d) else 0


def check_disk(r: Run, ctx: dict) -> str:
    a = r.a
    if a.min_free_bytes is not None:
        need = a.min_free_bytes
    elif a.cmd_kind == "lists":
        need = int(1.25 * dir_bytes(os.path.join(a.out, "lists"))) + FLOOR_FREE
    else:
        chg = sum(f["bytes"] for f in changed_files(ctx["new_doc"], ctx["old_doc"] if a.cmd_kind == "daily" else None))
        need = int(1.25 * chg) + FLOOR_FREE
    spots = {a.out, getattr(a, "stage_dir", None) or a.out}
    for sp in sorted(spots):
        have = free_bytes(sp)
        if have < need:
            raise Refused(f"{sp}: {have / 2**30:.1f} GiB free, this publish needs about {need / 2**30:.1f} GiB (changed files x1.25 + 1 GiB)")
    return f"{need / 2**30:.1f} GiB needed, {min(free_bytes(s) for s in spots) / 2**30:.1f} GiB free"


def is_binary(path: str) -> bool:
    with open(path, "rb") as f:
        head = f.read(8192)
    return b"\0" in head


def check_names(r: Run, ctx: dict, deadline: float) -> str:
    import hf_dataset as hd
    import install as inst
    pats = tuple(hd.BINARY_PATTERNS) + HUB_BINARY
    names = ctx["files"]                                   # [(stored path, local file or None)]
    bad = []
    for sp, local in names:
        if time.monotonic() > deadline:
            raise Refused("the file-name check did not finish inside its budget")
        why = None
        try:
            inst.safe_rel(sp)
        except Exception as e:  # noqa: BLE001 - whatever the installer's own path rule says
            why = f"not a safe path ({e})"
        if why is None and (len(sp) > PATH_MAX or any(len(c) > NAME_MAX for c in sp.split("/"))):
            why = f"path over {PATH_MAX} or a name over {NAME_MAX} characters"
        if why is None and (any(c in sp for c in "*?[]\\") or any(ord(c) < 32 for c in sp)):
            why = "a glob, backslash or control character (the upload removes paths by exact name)"
        if why is None and (sp == ".gitattributes" or sp.split("/")[0] == ".git"):
            why = "a name the Hub reserves"
        if why is None and local and not fnmatch.fnmatch(os.path.basename(sp), "*.json"):
            base = os.path.basename(sp)
            if not any(fnmatch.fnmatch(base, p) for p in pats) and os.path.getsize(local) <= PLAIN_GIT_MAX and is_binary(local):
                why = "a small binary file the Hub would refuse as plain git (its extension is on no binary pattern: add it to hf_dataset.BINARY_PATTERNS; files over 10 MB go as LFS whatever they are called)"
        if why:
            bad.append(f"{sp}: {why}")
    if bad:
        raise Refused(f"{len(bad)} file names the Hub would refuse (first: {bad[:3]})")
    return f"{len(names)} names ok"


def check_words(r: Run, ctx: dict, deadline: float) -> str:
    import release_check as rc
    errs = []
    for note in r.a.note or []:
        m = rc.INTERNAL_WORDS.search(note)
        if m:
            errs.append(f"--note says {m.group(0)!r}")
    if r.a.cmd_kind != "lists":
        errs += rc.internal_errors(r.a.new, [f["path"] for f in ctx["new_doc"]["files"]])
        if r.a.pkg and os.path.isdir(r.a.pkg):
            for n in ("update.json", "package.json"):
                p = os.path.join(r.a.pkg, n)
                if os.path.isfile(p):
                    m = rc.INTERNAL_WORDS.search(open(p, encoding="utf-8").read())
                    if m:
                        errs.append(f"{p} says {m.group(0)!r}")
    if errs:
        raise Refused(f"internal words would ship ({len(errs)}; first: {errs[:2]})")
    return "nothing internal in what the release says about itself"


def check_rows(r: Run, ctx: dict, deadline: float) -> str:
    """No row of another SQLite file names a doc_id the registry has tombstoned (c3f1772c: 30,564 facts rows; the package was refused)."""
    new = r.a.new
    reg = os.path.join(new, "registry.sqlite")
    if r.a.cmd_kind == "lists" or not os.path.isfile(reg):
        return "no registry: nothing to check"
    db = sqlite3.connect(f"file:{reg}?mode=ro", uri=True)
    has = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'tombstones'").fetchone()
    tomb = {x[0] for x in db.execute("SELECT doc_id FROM tombstones")} if has else set()
    db.close()
    if not tomb:
        return "no tombstones"
    fresh = set(tomb)                                      # tombstones the old release did not have: they can kill rows in files that did not change
    oldreg = os.path.join(r.a.old, "registry.sqlite")
    if r.a.cmd_kind == "daily" and os.path.isfile(oldreg):
        odb = sqlite3.connect(f"file:{oldreg}?mode=ro", uri=True)
        if odb.execute("SELECT 1 FROM sqlite_master WHERE name = 'tombstones'").fetchone():
            fresh -= {x[0] for x in odb.execute("SELECT doc_id FROM tombstones")}
        odb.close()
    chg = {f["path"] for f in changed_files(ctx["new_doc"], ctx["old_doc"])} if r.a.cmd_kind == "daily" and ctx["old_doc"] else None
    scanned, rows = 0, 0
    for f in ctx["new_doc"]["files"]:
        p = f["path"]
        if not p.endswith(".sqlite") or p == "registry.sqlite":
            continue
        ids = tomb if chg is None or p in chg else fresh   # an unchanged file was checked against the old tombstones when it was published
        if not ids:
            continue
        db = sqlite3.connect(f"file:{os.path.join(new, p)}?mode=ro", uri=True)
        db.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 100000)
        try:
            db.execute("CREATE TEMP TABLE _tomb (id INTEGER PRIMARY KEY)")
            db.executemany("INSERT OR IGNORE INTO _tomb VALUES (?)", ((i,) for i in ids))
            vt = {n for (n,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND sql LIKE 'CREATE VIRTUAL%'")}
            for (t,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
                if any(t.startswith(v + "_") for v in vt) or t in vt or t.startswith("sqlite_"):
                    continue
                if "doc_id" in [c[1] for c in db.execute(f'PRAGMA table_info("{t}")')]:
                    n = db.execute(f'SELECT count(*) FROM "{t}" WHERE doc_id IN (SELECT id FROM _tomb)').fetchone()[0]
                    if n:
                        raise Refused(f"{p}.{t}: {n} rows point at an article the registry has deleted (tombstoned doc_ids): purge them first (wiki_daily.purge_tombstoned)")
                    rows += 1
        except sqlite3.OperationalError as e:
            raise Refused(f"{p}: the dead-row check did not finish ({e}): it must not be skipped")
        finally:
            db.close()
        scanned += 1
    return f"{len(tomb)} tombstones ({len(fresh)} new), {scanned} files, {rows} tables, no dead rows"


def preflight(r: Run, ctx: dict) -> list:
    a = r.a
    plan = [("code", check_code), ("answers", check_answers), ("acceptance", check_acceptance), ("signer", check_signer), ("disk", check_disk),
            ("names", check_names), ("words", check_words), ("rows", check_rows)]
    if a.cmd_kind == "lists":
        plan = [p for p in plan if p[0] in ("code", "signer", "disk", "words")] + [("lists", check_lists_inputs)]
    out, t_all = [], time.monotonic()
    for name, fn in plan:
        t = time.monotonic()
        budget_end = min(t_all + a.preflight_budget, t + a.check_budget)
        try:
            res = fn(r, ctx, budget_end) if fn in (check_names, check_words, check_rows) else fn(r, ctx)
            row = {"check": name, "ok": True, "detail": res}
        except Refused as e:
            row = {"check": name, "ok": False, "detail": str(e)}
        except Exception as e:  # noqa: BLE001 - a check that crashes is a refusal: nothing is skipped silently
            row = {"check": name, "ok": False, "detail": f"the check itself failed: {type(e).__name__}: {e}"}
        row["seconds"] = round(time.monotonic() - t, 2)
        out.append(row)
        log(f"preflight {name}: {'ok' if row['ok'] else 'REFUSED'} ({row['seconds']} s) {row['detail']}")
    total = time.monotonic() - t_all
    if total > a.preflight_budget:
        out.append({"check": "budget", "ok": False, "detail": f"the preflight took {total:.0f} s, over its {a.preflight_budget:.0f} s budget", "seconds": round(total, 2)})
    return out


def check_lists_inputs(r: Run, ctx: dict) -> str:
    a = r.a
    if not a.fits or any(not f.strip() for f in a.fits):
        raise Refused("no --fits (or an empty one): the lists name no release they fit, nothing is published")
    if not a.release:
        raise Refused("no --release")
    for f, what in ((a.store, "--store"), (a.allow, "--allow")):
        if not f or not os.path.isfile(f):
            raise Refused(f"{what} {f!r} is not a file")
    if os.path.getsize(a.allow) == 0:
        raise Refused(f"{a.allow} is empty: no name is publishable")
    return f"store, allow list ({os.path.getsize(a.allow)} bytes) and {len(a.fits)} fits there"


# ================================================================================================ the steps
def pubhex(a) -> str:
    import hf_dataset as hd
    return hd.public_hex(a.key)


def need_pre(r: Run, res: list) -> None:
    bad = [x for x in res if not x["ok"]]
    if bad:
        raise Refused("preflight refused, nothing was started: " + " | ".join(f"{x['check']}: {x['detail']}" for x in bad))


def build_pub_from_release(r: Run, scratch: str) -> str:
    """A daily release has no transport map: the files go up as they are, beside manifest.json(.sig) (as wiki-daily-publish did)."""
    new, pub = r.a.new, os.path.join(scratch, "pub")
    os.makedirs(pub)
    files = os.path.join(pub, "files")
    try:
        shutil.copytree(new, files, copy_function=os.link)
    except OSError:
        shutil.rmtree(files, ignore_errors=True)
        shutil.copytree(new, files)
    for n in ("manifest.json", "manifest.json.sig"):
        shutil.move(os.path.join(files, n), os.path.join(pub, n))
    return pub


def hop_check_stage(stage: str, rid: str) -> list:
    """After staging: every update package INTO this release holds a valid affected.bin that its signed package.json lists."""
    import install as inst
    latest = json.load(open(os.path.join(stage, "latest.json"), encoding="utf-8"))
    problems = []
    if latest.get("release") != rid:
        problems.append(f"latest.json names {latest.get('release')!r}, not {rid!r}")
    if not latest.get("updates"):
        problems.append("the staged release has no update package into it")
    for frm, dest in (latest.get("updates") or {}).items():
        pk = json.load(open(os.path.join(stage, dest, "package.json"), encoding="utf-8"))
        if "affected.bin" not in {f["path"] for f in pk["files"]}:
            problems.append(f"{dest}/package.json (hop from {frm}) does not list affected.bin")
        elif inst.read_affected(os.path.join(stage, dest, "affected.bin")) is None:
            problems.append(f"{dest}/affected.bin is not a valid affected.bin (magic LOAFF1 + 8-byte hashes)")
    return problems


def needs_args(a) -> list:
    """--needs-program for the tool that writes the file; a value that is not a program version is refused before any step."""
    if not getattr(a, "needs_program", None):
        return []
    import hf_dataset as hd
    try:
        hd.needs_program_arg(a.needs_program)
    except hd.DatasetError as e:
        raise Refused(str(e))
    return ["--needs-program", a.needs_program]


def run_data(r: Run) -> dict:
    a = r.a
    out = os.path.abspath(a.out)
    a.out = out
    new_doc, old_doc = read_manifest(a.new), read_manifest(a.old)
    a.pkg = os.path.abspath(a.pkg) if a.pkg else None
    rid = new_doc["release"]
    if a.cmd_kind == "full" and not a.pub:
        raise Refused("a full release needs --pub (assemble.py's publish folder)")
    if a.cmd_kind == "daily":
        files = [(f["path"], os.path.join(a.new, f["path"])) for f in new_doc["files"]]
    else:
        pf = os.path.join(a.pub, "files")
        if not os.path.isdir(pf):
            raise Refused(f"{pf} is not a folder")
        files = [(os.path.relpath(os.path.join(dp, f), pf).replace(os.sep, "/"), os.path.join(dp, f)) for dp, _, fs in os.walk(pf) for f in fs]
        chg = {f["path"] for f in changed_files(new_doc, old_doc)}
        files = [(sp, lp) for sp, lp in files if re.sub(r"\.(zst|xz)$", "", sp) in chg or sp in chg]
    parent_doc = None
    if a.parent:
        parent_doc = read_manifest(a.parent) if os.path.isdir(a.parent) else json.load(open(a.parent, encoding="utf-8"))
    ctx = {"new_doc": new_doc, "old_doc": old_doc, "files": files, "parent_doc": parent_doc}
    stage = os.path.abspath(a.stage_dir) if a.stage_dir else os.path.join(out, "stage")
    a.stage_dir = stage
    if a.no_answers_reason:
        r.alert("search: a data release is published WITHOUT its answers", f"{rid}: {a.no_answers_reason}")
    if getattr(a, "no_acceptance_reason", None) and a.cmd_kind == "daily":
        r.alert("search: a daily release is published WITHOUT its acceptance", f"{rid}: {a.no_acceptance_reason}")
    # ---- 1. preflight, before anything is written
    res = preflight(r, ctx)
    need_pre(r, res)
    # ---- what this run may remove: only what a marked earlier run wrote
    if os.path.exists(out):
        clear_own(out)
    elif os.path.exists(out + ".publish-run"):
        os.unlink(out + ".publish-run")
    os.makedirs(out)
    mark(out)
    for p in (stage, stage + ".partial"):
        if os.path.lexists(p):
            clear_own(p)
    mark(stage)
    mark(stage + ".partial")
    try:
        scratch = os.path.join(out, "work")
        os.makedirs(scratch)
        key = a.key
        ign = [x for p in (a.ignore.split() if a.ignore else []) for x in ("--ignore", p)]
        pkg = a.pkg
        aff_file = None
        if pkg and os.path.isdir(pkg) and hop_affected(pkg) is not None:
            log(f"the package {pkg} already holds affected.bin")
        elif not a.no_answers_reason:
            delta = os.path.join(out, "delta")
            log(f"1/6 what changed (release_delta): {a.old} -> {a.new}")
            doc = r.call("release_delta.py", "delta", a.old, a.new, delta, *ign)
            open(os.path.join(out, "delta.json"), "w", encoding="utf-8").write(doc)
            log("2/6 the answers it may change (names, as hashes only)")
            aff_file = os.path.join(out, "affected.bin")
            rep_json = r.call("release_delta.py", "affected", "--store", a.store, "--old-release", a.old_id, "--delta", delta, "--hashes-out", aff_file)
            try:
                if json.loads(rep_json).get("answers") == 0:
                    raise Refused(f"the store examined no answer of {a.old_id!r}: affected.bin would vouch for nothing")
            except ValueError:
                pass
        else:
            log("1-2/6 no delta and no affected answers: --no-answers-reason was given")
        if pkg and os.path.isdir(pkg):
            if aff_file:
                shutil.copyfile(aff_file, os.path.join(pkg, "affected.bin"))      # written into the job's own package, listed by stage
            log(f"3/6 the package: {pkg} (built by the daily job; its self-test ran at the build)")
        else:
            pkg = os.path.join(out, "pkg")
            log("3/6 the package (narrow diff, signed) and its self-test")
            r.call("update_pkg.py", "build", a.old, a.new, pkg, "--sign", key, *(["--affected", aff_file] if aff_file else []))
        pub = a.pub if a.cmd_kind == "full" else build_pub_from_release(r, scratch)
        log(f"4/6 stage (chain kept from {a.prev_stage or 'nothing'}) and check")
        prev = ["--prev", a.prev_stage] if a.prev_stage else []
        r.call("hf_dataset.py", "stage", pub, stage, "--repo", a.repo, "--sign", key, "--update", pkg, *prev, *needs_args(a))
        if os.path.exists(stage + ".partial.publish-run"):
            os.unlink(stage + ".partial.publish-run")
        hexkey = pubhex(a)
        r.call("hf_dataset.py", "check", stage, "--pubkey", hexkey)
        if not a.no_answers_reason:
            bad = hop_check_stage(stage, rid)
            if bad:
                raise Refused("the staged hop does not carry its answers: " + "; ".join(bad))
        compat = "skipped: no worker runs a data release through released installers yet (covers lists); hf_dataset check passed"
        if a.compat_cmd:
            p = subprocess.run(a.compat_cmd, shell=True, stdin=subprocess.DEVNULL)
            if p.returncode != 0:
                raise Refused(f"the compatibility check refused this release (exit {p.returncode}): {a.compat_cmd}")
            compat = f"passed: {a.compat_cmd}"
        log(f"5/6 compatibility: {compat}")
        shutil.rmtree(scratch)
    finally:
        if os.path.exists(stage + ".partial.publish-run"):
            os.unlink(stage + ".partial.publish-run")
    rec = {"kind": a.cmd_kind, "release": rid, "channel": a.channel, "stage": stage, "preflight": res, "compat": compat,
           "needs_program": json.load(open(os.path.join(stage, "latest.json"), encoding="utf-8")).get("needs_program"),
           "no_answers_reason": a.no_answers_reason or None}
    if a.until == "stage":
        rec["state"] = "staged"
        return rec
    rec["upload"] = upload_stage(r, stage, rid, a.channel, a.repo, a.token_file, a.upload, [a.prev_stage] if a.prev_stage else [])
    rec["state"] = "published" if a.upload else "dry-run"
    return rec


def upload_stage(r: Run, stage: str, rid: str, channel: str, repo: str, token_file: str | None, send: bool, owned: list) -> dict:
    if channel not in CHANNELS:
        raise Refused(f"--channel is required to upload and is beta or stable, not {channel!r}")
    import hf_dataset as hd
    removable = sorted({p for d in owned if d and os.path.isdir(d) for p in hd.walk(d)})
    owned_file = os.path.join(os.path.dirname(os.path.abspath(stage)), os.path.basename(stage) + ".owned.txt")
    with open(owned_file, "w", encoding="utf-8") as f:
        f.write("".join(p + "\n" for p in removable))
    base = ["upload", stage, "--repo", repo, "--channel", channel, "--only-remove-from", owned_file]
    # 2.6: the stage last sent is on the Hub already; hf_dataset sends only what differs from it when a pointer there proves that, else the whole folder as before
    since = next((d for d in owned if d and os.path.isdir(d)), None)
    if since:
        base += ["--since", os.path.abspath(since)]
    plan = r.call("hf_dataset.py", *base, "--dry-run")
    log(f"6/6 upload plan ({channel}): {' '.join(plan.split())[:300]}")
    if not send:
        return {"sent": False, "plan": json.loads(plan) if plan.strip().startswith("{") else plan}
    if not token_file or not os.path.isfile(token_file) or os.path.getsize(token_file) == 0:
        raise Refused("--upload needs --token-file (a Hugging Face write token)")
    res = r.call("hf_dataset.py", *base, "--token-file", token_file)
    log(f"published {rid} to {repo} ({channel})")
    return {"sent": True, "result": json.loads(res) if res.strip().startswith("{") else res}


# ================================================================================================ lists
def run_lists(r: Run) -> dict:
    a = r.a
    out = os.path.abspath(a.out)
    a.out = out
    a.new = out
    ctx = {"new_doc": None, "old_doc": None, "files": []}
    res = preflight(r, ctx)
    need_pre(r, res)
    if a.no_compat_reason:
        r.alert("search: lists were published WITHOUT the installer compatibility check", a.no_compat_reason)
    flag = os.path.join(out, ".compat-refused")
    for p in (flag, os.path.join(out, ".compat-last.json")):
        if os.path.exists(p):
            os.unlink(p)                                     # this command's own marker and result of the last run
    key = a.key
    cmd = ["build", "--store", a.store, "--out", out, "--key", key, "--release", a.release, "--allow", a.allow]
    for f in a.fits:
        cmd += ["--fits", f]
    cmd += needs_args(a)
    cmd += (["--base"] if a.base else []) + (["--card-fields", a.card_fields] if a.card_fields else []) + (["--refresh-embedded"] if a.refresh_embedded else [])
    log("1/4 build the lists")
    r.call("lists_build.py", *cmd)
    log("2/4 what the build says: names and words")
    mp = os.path.join(out, "lists", "manifest.json")
    body = open(mp, "rb").read()
    import release_check as rc
    m = rc.INTERNAL_WORDS.search(body.decode("utf-8", "replace"))
    if m:
        raise Refused(f"the lists manifest says {m.group(0)!r}: internal words do not ship")
    doc = json.loads(body)
    import install as inst
    try:
        inst.check_lists_manifest(body)
    except Exception as e:  # noqa: BLE001
        raise Refused(f"the installer's own check refuses the lists manifest: {e}")
    if not doc.get("needs_program"):
        raise Refused("the lists manifest names no needs_program: it must say the oldest program that reads it")
    for p in doc.get("parts", []) + ([doc["verify"]] if doc.get("verify") else []):
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,200}", str(p["name"])):
            raise Refused(f"part name {p['name']!r} is not a plain name")
    if a.no_compat_reason:
        compat = f"skipped: {a.no_compat_reason}"
    else:
        log(f"3/4 compatibility with the last {a.compat_last} released installers")
        pk = "ed25519:" + pubhex(a)
        cc = r.tool("compat_check.py") if "compat_check.py" in r.tools else os.path.join(a.code_dir, "tools", "compat_check.py")
        p = subprocess.run([sys.executable, cc, "--candidate", out, "--pubkey", pk, "--last", str(a.compat_last), "--cache", os.path.join(out, ".compat-cache"), "--json"],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL)
        open(os.path.join(out, ".compat-last.json"), "w", encoding="utf-8").write(p.stdout)
        if p.returncode != 0:
            open(flag, "w").close()
            raise Refused(f"REFUSED by the compatibility check, nothing uploaded (exit {p.returncode})")
        compat = "passed"
    rec = {"kind": "lists", "release": a.release, "channel": a.channel, "preflight": res, "compat": compat, "needs_program": doc["needs_program"]}
    if a.until == "stage":
        rec["state"] = "built"
        return rec
    up = ["upload", "--out", out, "--repo", a.repo, "--channel", a.channel]
    plan = r.call("lists_build.py", *up, "--dry-run")
    log(f"4/4 upload plan ({a.channel}): {' '.join(plan.split())[:300]}")
    if a.upload:
        if not a.token_file or not os.path.isfile(a.token_file):
            raise Refused("--upload needs --token-file")
        r.call("lists_build.py", *up, "--token-file", a.token_file)
        rec["state"] = "published"
    else:
        rec["state"] = "dry-run"
    return rec


# ================================================================================================ send a staged release
def run_send(r: Run) -> dict:
    a = r.a
    stage = os.path.abspath(a.stage_dir)
    latest = json.load(open(os.path.join(stage, "latest.json"), encoding="utf-8"))
    rid = latest["release"]
    if a.no_answers_reason:
        r.alert("search: a data release is published WITHOUT its answers", f"{rid}: {a.no_answers_reason}")
    else:
        bad = hop_check_stage(stage, rid)
        if bad:
            raise Refused("the staged hop does not carry its answers: " + "; ".join(bad))
    rec = {"kind": "send", "release": rid, "channel": a.channel}
    rec["upload"] = upload_stage(r, stage, rid, a.channel, a.repo, a.token_file, not a.dry_run, a.owned_stage)
    rec["state"] = "dry-run" if a.dry_run else "published"
    return rec


# ================================================================================================ promote beta to stable
def beta_head(kind: str, repo: str, token_file: str):
    """The version the beta pointer names now: (beta, stable), each None when that pointer is not published.
    data: latest-beta.json / latest.json `release`; lists: lists/manifest-beta.json / lists/manifest.json `version`."""
    from huggingface_hub import hf_hub_download
    tok = open(token_file).read().strip()
    name, field = ("latest", "release") if kind == "data" else ("lists/manifest", "version")

    def head(path):
        try:
            return json.load(open(hf_hub_download(repo, path, repo_type="dataset", token=tok), encoding="utf-8"))[field]
        except Exception:  # noqa: BLE001 - not published
            return None
    return head(name + "-beta.json"), head(name + ".json")


def beta_after(repo: str, token_file: str, release: str) -> list:
    """The releases that build on `release` along beta's daily chain, oldest first, ending at the beta head (latest-beta.json's chain, which an
    install walks). [] when `release` is the head; None when it is not on beta's line at all. Read with the token, like beta_head."""
    from huggingface_hub import hf_hub_download
    doc = json.load(open(hf_hub_download(repo, "latest-beta.json", repo_type="dataset", token=open(token_file).read().strip(), force_download=True), encoding="utf-8"))
    if doc["release"] == release:
        return []
    tos = [h["to"] for h in doc.get("chain") or [] if not h.get("shortcut")]     # a shortcut (hf_dataset.py add-shortcut) is not a step of the line
    return tos[tos.index(release) + 1:] if release in tos else None


def run_promote(r: Run) -> dict:
    """data|lists: beta -> stable, only when the beta boxes' self-tests are green for exactly the version beta names."""
    a = r.a
    import beta_gate as bg
    log(f"1/3 which {a.kind} version beta names")
    beta, stable = beta_head(a.kind, a.repo, a.token_file)
    if not beta:
        raise Refused(f"nothing to promote: the {a.kind} beta pointer is not published")
    later = []
    if a.release:                      #: a release that beta has moved past (one day on beta, the head is already the next day's)
        if a.kind != "data":
            raise Refused("--release is for the data release only")
        if a.version and a.version != a.release:
            raise Refused(f"--version {a.version} and --release {a.release} name different releases")
        later = beta_after(a.repo, a.token_file, a.release)
        if later is None:
            raise Refused(f"--release {a.release} is not on beta's line (the head {beta} and its chain): promote what beta carried")
        beta = a.release
    elif a.version and a.version != beta:
        raise Refused(f"--version {a.version} is not what beta names ({beta}): promote what the beta boxes were tested on")
    if beta == stable:
        return {"kind": "promote", "what": a.kind, "version": beta, "state": "noop", "why": "stable already names it"}
    log(f"2/3 the beta boxes' self-tests for {a.kind} {beta}" + (f" or a later release that builds on it ({len(later)})" if later else ""))
    boxes = bg.parse_boxes(a.box) if a.box else bg.boxes_from_fleet(a.fleet)
    age = a.max_age_hours or (None if a.box else bg.max_age_from_fleet(a.fleet)) or bg.MAX_AGE_H
    g = bg.evaluate_any(a.kind, [beta] + later, boxes, age) if a.release else bg.evaluate(a.kind, beta, boxes, age)
    for ln in g["green"]:
        log("  " + ln)
    if not g["ok"]:
        for ln in g["refused"]:
            log("  NOT GREEN: " + ln)
        r.alert(f"search: promotion of {a.kind} {beta} to stable refused", "; ".join(g["refused"]))
        raise Refused(f"{a.kind} {beta} stays on beta: " + "; ".join(g["refused"]))
    tool, extra = ("hf_dataset.py", []) if a.kind == "data" else ("lists_build.py", [])
    log(f"3/3 stable := beta ({a.kind} {beta})" + (" [dry run]" if a.dry_run else ""))
    r.call(tool, "promote", "--repo", a.repo, "--token-file", a.token_file, "--gate-checked-by-publish", *(["--release", a.release] if a.release else []),
           *(["--dry-run"] if a.dry_run else []), *extra)
    return {"kind": "promote", "what": a.kind, "version": beta, "was_stable": stable, "boxes": g["green"],
            "state": "dry-run" if a.dry_run else "promoted"}


# ================================================================================================ command line
def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--channel", choices=CHANNELS, help="beta (our boxes) or stable (everyone); required unless the run stops at --until stage")
        p.add_argument("--repo", help="ORG/NAME of the dataset")
        p.add_argument("--key", help="the release key: a PEM path, or signer:CONF")
        p.add_argument("--token-file")
        p.add_argument("--upload", action="store_true", help="send it; without this a run stops after the dry-run upload plan")
        p.add_argument("--until", choices=("stage", "upload"), default="upload", help="stage: stop after stage + check (the daily job's staging)")
        p.add_argument("--out", help="a NEW folder for this run's files (or one a marked earlier run of this command wrote)")
        p.add_argument("--code-dir", default=os.path.abspath(os.path.join(HERE, "..")), help="the code copy to check (default: the one this file is in)")
        p.add_argument("--signer-config", help="signer.json to evaluate the signer's own allow-list with (default: the built-in rule)")
        p.add_argument("--min-free-bytes", type=int)
        p.add_argument("--preflight-budget", type=float, default=BUDGET_S)
        p.add_argument("--check-budget", type=float, default=CHECK_BUDGET_S, help="one check's own limit (the dead-row check of a daily with a whole lookup.sqlite took 330 s on indexhost)")
        p.add_argument("--note", action="append", help="text this run will publish (checked for internal words)")
        p.add_argument("--alert-file", help="where alerts are appended as JSON lines (default OUT.alerts.jsonl); the shell entry sends them")
        p.add_argument("--tool", action="append", help="NAME=PATH: use another copy of a release tool (tests)")
        p.add_argument("--record", help="write the run's record (JSON) here as well as to stdout")
        p.add_argument("--needs-program", help="the oldest program that can read this release (needs_program in latest.json / the lists manifest); "
                       "default hf_dataset.NEEDS_PROGRAM")

    r = sub.add_parser("run")
    ks = r.add_subparsers(dest="cmd_kind", required=True)
    for k in ("full", "daily"):
        p = ks.add_parser(k)
        common(p)
        p.add_argument("--old", required=True, help="the release installs are on, uncompressed")
        p.add_argument("--new", required=True, help="the new release, uncompressed")
        p.add_argument("--pub", help="full: assemble.py's publish folder (files/<path>[.zst] + manifest.json(.sig))")
        p.add_argument("--pkg", help="an update package already built for this hop (the daily job's); else it is built here")
        p.add_argument("--parent", help="daily: the FULL release the daily id continues (its folder or manifest.json): the signer compares a daily with it, "
                       "not with the previous daily; not needed when --old is that release")
        p.add_argument("--prev-stage", help="the stage of the old release: its chain is kept, and its paths are the only ones an upload may remove")
        p.add_argument("--stage-dir", help="where the stage goes (default OUT/stage)")
        p.add_argument("--store", help="the finished-answers store holding the old release's answers")
        p.add_argument("--old-id", help="the old release's id as the store names it")
        p.add_argument("--no-answers-reason", help="publish this hop without affected.bin: the reason, logged and alerted")
        p.add_argument("--acceptance", help="daily: the acceptance file of this release (release/daily_acceptance.py run), which must have passed")
        p.add_argument("--no-acceptance-reason", help="daily: publish without the acceptance: the reason, logged and alerted")
        p.add_argument("--ignore", default=os.environ.get("IGNORE", "models/rerank-turbo"), help="release paths the engine does not read, space separated")
        p.add_argument("--compat-cmd", help="a shell command that runs a data release through released installers; none exists yet")
    p = ks.add_parser("lists")
    common(p)
    p.add_argument("--store", required=True)
    p.add_argument("--release", required=True)
    p.add_argument("--fits", action="append", default=[])
    p.add_argument("--allow", required=True)
    p.add_argument("--base", action="store_true")
    p.add_argument("--card-fields", default="")
    p.add_argument("--refresh-embedded", action="store_true")
    p.add_argument("--compat-last", type=int, default=3)
    p.add_argument("--no-compat-reason", help="skip the installer compatibility check: the reason, logged and alerted")
    s = sub.add_parser("send", help="upload a staged release")
    common(s)
    s.add_argument("--stage-dir", required=True)
    s.add_argument("--owned-stage", action="append", default=[], help="a stage this command wrote earlier: its paths may be removed from the dataset")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--no-answers-reason")
    pm = sub.add_parser("promote", help="beta -> stable for the data release or the lists, only when the beta boxes' self-tests are green for that exact version")
    pm.add_argument("kind", choices=("data", "lists"))
    pm.add_argument("--repo", required=True)
    pm.add_argument("--token-file", required=True)
    pm.add_argument("--release", help="data: promote this release (beta carried it; its pointer is read at its tag) instead of the beta head; the gate then accepts a box green on it or on a later release that builds on it")
    pm.add_argument("--version", help="the version you expect beta to name (refused when it names another)")
    pm.add_argument("--fleet", default=os.path.join(HERE, "..", "fleet", "fleet.toml"), help="where [[beta.box]] lists the boxes")
    pm.add_argument("--box", action="append", default=[], help="NAME=file:PATH or NAME=cmd:COMMAND (replaces fleet.toml's boxes; tests)")
    pm.add_argument("--max-age-hours", type=float)
    pm.add_argument("--dry-run", action="store_true")
    pm.add_argument("--alert-file")
    pm.add_argument("--tool", action="append")
    pm.add_argument("--record")
    return ap


def main(argv=None) -> int:
    a = parser().parse_args(argv)
    if a.cmd == "promote":
        a.cmd_kind = "promote"
        a.out = None
        r = Run(a)
        try:
            rec, rc = run_promote(r), 0
        except Refused as e:
            log(f"REFUSED: {e}")
            rec, rc = {"state": "refused", "reason": str(e), "kind": "promote", "what": a.kind}, 2
        except StepFailed as e:
            log(f"FAILED: {e}")
            rec, rc = {"state": "failed", "reason": str(e), "kind": "promote", "what": a.kind}, 1
        except Exception as e:  # noqa: BLE001 - a gate that cannot be evaluated is a refusal
            log(f"REFUSED: the gate could not run: {type(e).__name__}: {e}")
            rec, rc = {"state": "refused", "reason": f"the gate could not run: {e}", "kind": "promote", "what": a.kind}, 2
        text = json.dumps(rec, indent=1, default=str)
        if a.record:
            open(a.record, "w", encoding="utf-8").write(text + "\n")
        print(text)
        return rc
    if a.cmd == "send":
        a.cmd_kind = "send"
        a.out = a.out or os.path.dirname(os.path.abspath(a.stage_dir))
    if a.cmd == "send" or a.until == "upload":
        if a.channel not in CHANNELS:
            print("refused: --channel beta|stable is required (every upload names its channel)", file=sys.stderr)
            return 2
    r = Run(a)
    t0 = time.monotonic()
    try:
        if a.cmd == "send":
            rec = run_send(r)
        elif a.cmd_kind == "lists":
            rec = run_lists(r)
        else:
            rec = run_data(r)
        rc = 0
    except Refused as e:
        log(f"REFUSED: {e}")
        rec, rc = {"state": "refused", "reason": str(e), "kind": a.cmd_kind}, 2
    except StepFailed as e:
        log(f"FAILED: {e}")
        rec, rc = {"state": "failed", "reason": str(e), "kind": a.cmd_kind}, 1
    rec["seconds"] = round(time.monotonic() - t0, 1)
    rec["steps"] = r.steps
    text = json.dumps(rec, indent=1, default=str)
    if a.record:
        open(a.record, "w", encoding="utf-8").write(text + "\n")
    print(text)
    return rc


if __name__ == "__main__":
    sys.exit(main())
