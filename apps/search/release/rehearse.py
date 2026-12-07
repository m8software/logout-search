#!/usr/bin/env python3
"""rehearse.py: the minute-zero rehearsal of the daily Wikipedia job (phase 1.3).

    rehearse.py run [--code DIR] [--sign KEY|signer:CONF] [--token-file F] [--release-dir DIR ...] [--sample-package DIR]
                    [--free PATH=GIB ...] [--work DIR] [--budget 60]

Every late fault of the daily's history (9 of them, 24 min to 2 h 39 min into a run) was found at the END of a long build. This pushes a tiny
fixture release through every step that came late, in the container and with the mounts the real run uses, BEFORE the build starts, and refuses
the run on any fault. Each check runs, whatever the others said, and every fault is reported by name; the exit code is 1 when there is one.

  code         every file of release/pipeline-files.txt and of serve/api/engine-files.txt is in the code copy (a `need`/`built` file is
               named on purpose), and the tools the pipeline imports import (search_api, wiki_daily, update_pkg, hf_dataset, publish, ...)
  signing      the signing path exactly as the job calls it: --sign goes through daily_stages.sign_spec (a `signer:CONF` spec stays as it is,
               a key path becomes absolute) and then through hf_dataset.sign. In signer mode a REAL round trip to the signer (its `pubkey`
               op: it signs nothing, logs nothing as a signature) must return the pinned key; the fixture itself is signed with a test key then,
               because the signer would refuse a fixture release. With a key file the fixture is signed with it and the signature verified.
               With neither, a test key: the report says which one ran
  names        every file name of the fixture (one of each suffix a release holds) is a name the Hub takes (publish.check_names: the
               .gitattributes binary rules; a .fieldnorm without its rule was refused on 2026-11-23)
  words        no internal word in a package note (release_check.INTERNAL_WORDS), in the fixture's and in --sample-package's update.json
  stage        hf_dataset.py stage and check on the fixture: signatures, sizes, licences, nothing unlisted, the words check on the card
  permissions  every file of each --release-dir (and of the staged fixture) is world-readable (the home engine runs as 1000)
  token        --token-file: the Hub says the token is valid (GET /api/whoami-v2; nothing is uploaded). A refused token is a fault; a Hub
               that does not answer is a warning (the send step retries)
  disk         every --free PATH=GIB has that much room

stdlib plus the sibling release tools. Exit 0 = every check passed, 1 = a fault, 2 = bad arguments.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(HERE, "..", "installer"), HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from daily_stages import sign_spec  # noqa: E402  (the one definition of the --sign value the job passes on)

BUDGET_S = 60.0
HUB = "https://huggingface.co"
LIST_NAME = "release/pipeline-files.txt"
# the modules the pipeline's entry points import, checked by importing them (a missing sibling file is an ImportError here, not 2 h in)
IMPORTS = ("search_api", "wiki_daily", "daily_stages", "update_pkg", "update_apply", "hf_dataset", "publish", "data_checks", "release_check", "release_v1",
           "release_sign")
NOTE = "text/wiki: 3 segments, the day's rows are one more; the index ships as the day's new segment files"      # what an update package's note reads like
# one small BINARY file of every suffix a release holds (tantivy's segment files, the IVF folder, the tables): the Hub refuses a binary file sent as plain
# git unless a .gitattributes rule makes it LFS/Xet (hf_dataset.BINARY_PATTERNS is that rule list)
SUFFIXES = ("fieldnorm", "idx", "pos", "term", "store", "fast", "del", "usearch", "i32", "u8", "bin")


class Fault(Exception):
    """A check says no; the message names the fault."""


def log(msg: str) -> None:
    print(f"rehearsal: {msg}", file=sys.stderr, flush=True)


# ------------------------------------------------------------------------------------------------ the list
def read_list(code: str) -> list[tuple[str, str]]:
    p = os.path.join(code, LIST_NAME)
    if not os.path.isfile(p):
        raise Fault(f"the code copy {code} has no {LIST_NAME}: it is older than the pipeline's file list; refresh the code copy (or rebuild the pipeline image)")
    out = []
    for ln in open(p, encoding="utf-8"):
        w = ln.split("#", 1)[0].split()
        if w:
            out.append((w[0], w[1] if len(w) > 1 else ""))
    return out


def engine_names(code: str) -> list[str]:
    p = os.path.join(code, "serve", "api", "engine-files.txt")
    if not os.path.isfile(p):
        raise Fault(f"{p} is missing: the code copy has no list of the engine's files")
    return [ln.split()[0] for ln in open(p, encoding="utf-8") if ln.strip() and not ln.lstrip().startswith("#")]


def missing_files(code: str) -> list[str]:
    """Every path the pipeline needs that the code copy lacks, named."""
    miss = []
    for path, flag in read_list(code):
        full = os.path.join(code, path)
        if path.endswith("/"):
            if not os.path.isdir(full) or not any(os.scandir(full)):
                miss.append(path)
        elif not os.path.isfile(full):
            miss.append(path + (" (built: a binary the image build makes)" if flag == "built" else ""))
        elif flag == "built" and not os.access(full, os.X_OK):
            miss.append(path + " (built, but not executable)")
    api = os.path.join(code, "serve", "api")
    miss += [f"serve/api/{n}" for n in engine_names(code) if not os.path.exists(os.path.join(api, n))]
    return miss


def check_code(ctx: dict) -> str:
    code = ctx["code"]
    miss = missing_files(code)
    if miss:
        raise Fault(f"the code copy {code} is incomplete, {len(miss)} missing: {', '.join(miss[:8])}" + (" ..." if len(miss) > 8 else ""))
    prelude = ("import sys, types\nfor d in %r:\n    sys.path.insert(0, d)\n"
               "try:\n    import psycopg\nexcept ImportError:\n    m = types.ModuleType('psycopg'); m.Error = Exception; sys.modules['psycopg'] = m\n"
               % ([os.path.join(code, d) for d in ("release", "importer", "installer", "tools/sqlite_lookups", "serve/api")],))
    snippet = prelude + ("import json\nbad = []\nfor mod in %r:\n    try:\n        __import__(mod)\n    except BaseException as e:\n"
                         "        bad.append('import %%s: %%s: %%s' %% (mod, type(e).__name__, str(e)[:160]))\nprint(json.dumps(bad))\n" % (IMPORTS,))
    r = subprocess.run([sys.executable, "-I", "-c", snippet], capture_output=True, text=True, timeout=55, stdin=subprocess.DEVNULL)
    try:
        bad = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        bad = [f"the import check itself died (exit {r.returncode}): {(r.stderr.strip().splitlines() or ['no message'])[-1][:200]}"]
    if bad:
        raise Fault(f"{len(bad)} of the pipeline's modules do not import from {code}: {'; '.join(bad[:4])}")
    return f"{len(read_list(code))} listed paths, {len(engine_names(code))} engine files, {len(IMPORTS)} modules import"


# ------------------------------------------------------------------------------------------------ keys and the fixture
def new_test_key(path: str) -> str:
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        pem = Ed25519PrivateKey.generate().private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        with open(path, "wb") as f:
            f.write(pem)
        return path
    except ImportError:
        r = subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", path], capture_output=True)
        if r.returncode != 0:
            raise Fault("no test key can be made: neither the cryptography package nor openssl is here")
        return path


def check_signing(ctx: dict) -> str:
    import hf_dataset as hd
    import install as inst
    import release_sign as rs
    spec = ctx["sign"]
    tmp = ctx["tmp"]
    ctx["test_key"] = new_test_key(os.path.join(tmp, "test-key.pem"))
    if spec is None:
        ctx["fixture_key"], ctx["signing_mode"] = ctx["test_key"], "test key (no signer config and no key file were given)"
        return ctx["signing_mode"]
    if "signer:" in spec and not spec.startswith("signer:"):
        raise Fault(f"the signer spec was made absolute: {spec!r} (a `signer:CONF` spec must reach the child as it is: abspath() turned it into /cwd/signer:CONF "
                    "and the package was never signed, day 20261124)")
    passed = sign_spec(spec)
    if spec.startswith("signer:"):
        if passed != spec:
            raise Fault(f"sign_spec changed {spec!r} into {passed!r}")
        try:
            conf = rs.load_conf(spec)
            conf["SIGNER_TIMEOUT"] = str(min(int(conf.get("SIGNER_TIMEOUT", "60")), 20))
            rep = rs._ask(conf, {"v": rs.PROTOCOL, "op": "pubkey"})
        except rs.SignerError as e:
            raise Fault(f"the signer round trip failed: {e}")
        if not rep.get("ok") or str(rep.get("pubkey", "")).lower() != conf["SIGNER_PUBKEY"]:
            raise Fault(f"the signer answered, but not with the pinned key (SIGNER_PUBKEY {conf['SIGNER_PUBKEY'][:12]}..., it said {str(rep.get('pubkey'))[:12]}...): {rep}")
        ctx["fixture_key"] = ctx["test_key"]
        ctx["signing_mode"] = f"real signer round trip (pubkey op, nothing signed) to {conf['SIGNER_USER']}@{conf['SIGNER_HOST']}; the fixture is signed with a test key"
        return ctx["signing_mode"]
    if not os.path.isfile(passed):
        raise Fault(f"--sign {spec!r} is neither a key file nor signer:CONF")
    body = b"rehearsal " + hashlib.sha256(spec.encode()).digest()
    try:
        sig = hd.sign(passed, body)
        pub = bytes.fromhex(hd.public_hex(passed))
    except Exception as e:  # noqa: BLE001 - whatever the signing path says
        raise Fault(f"the release key {passed} cannot sign: {type(e).__name__}: {e}")
    if not inst.ed25519_verify(pub, body, sig):
        raise Fault(f"a signature made with {passed} does not verify with its own public key")
    ctx["fixture_key"] = passed
    ctx["signing_mode"] = "key file: signed a test body and verified it"
    return ctx["signing_mode"]


def build_fixture(ctx: dict) -> None:
    """A tiny release (pub/manifest.json, pub/files/...) and an update package INTO it, signed with the fixture key."""
    import hf_dataset as hd
    tmp = ctx["tmp"]
    pub, pkg = os.path.join(tmp, "pub"), os.path.join(tmp, "pkg")
    files = os.path.join(pub, "files")
    names = {"LICENSES/NOTICE.txt": b"Wikipedia CC BY-SA 4.0\n", "text/wiki/meta.json": b'{"segments": []}\n', "vectors/ivf/ivf.json": b'{"release": "rehearsal-r2"}\n'}
    for suf in SUFFIXES:
        names[f"text/wiki/00000000000000000000000000000001.{suf}"] = b"\x00\x01\x02rehearsal\x00" + suf.encode()
    for role in ("registry", "lookup", "pictures"):
        p = os.path.join(files, f"{role}.sqlite")
        os.makedirs(files, exist_ok=True)
        db = sqlite3.connect(p)
        db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID")
        db.execute("INSERT INTO meta VALUES ('role', ?)", (role,))
        db.commit(); db.close()
    for rel, data in names.items():
        p = os.path.join(files, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "wb").write(data)
    listed = []
    for rel in sorted(hd.walk(files)):
        p = os.path.join(files, *rel.split("/"))
        lic = "CC BY-SA 4.0" if rel.startswith("text/wiki") else ("Apache-2.0" if rel.startswith("vectors") else "CC0-1.0")
        listed.append({"path": rel, "bytes": os.path.getsize(p), "sha256": hd.sha256_file(p), "licence": lic})
    m = {"format": 1, "release": "rehearsal-r2", "created": "2026-01-01T00:00:00Z", "files": listed, "total_bytes": sum(f["bytes"] for f in listed),
         "engine": {"tantivy": "0.26.2"}}
    body = json.dumps(m, indent=1, sort_keys=True).encode()
    open(os.path.join(pub, "manifest.json"), "wb").write(body)
    open(os.path.join(pub, "manifest.json.sig"), "wb").write(hd.sign(ctx["fixture_key"], body))
    os.makedirs(pkg)
    upd = {"format": 1, "from_release": "rehearsal-r1", "to_release": "rehearsal-r2", "to_manifest_sha256": hashlib.sha256(body).hexdigest(),
           "files": [], "notes": [ctx["note"]]}
    ubody = json.dumps(upd, indent=1, sort_keys=True).encode()
    open(os.path.join(pkg, "update.json"), "wb").write(ubody)
    open(os.path.join(pkg, "update.json.sig"), "wb").write(hd.sign(ctx["fixture_key"], ubody))
    ctx.update(pub=pub, pkg=pkg, fixture_files=[(rel, os.path.join(files, *rel.split("/"))) for rel in sorted(hd.walk(files))])


def check_fixture(ctx: dict) -> str:
    if not ctx.get("fixture_key"):
        raise Fault("no fixture: the signing check did not give it a key")
    build_fixture(ctx)
    return f"{len(ctx['fixture_files'])} files and an update package, signed"


def check_names(ctx: dict) -> str:
    import hf_dataset as hd
    import publish
    if ctx.get("drop_pattern"):
        hd.BINARY_PATTERNS = tuple(p for p in hd.BINARY_PATTERNS if p != ctx["drop_pattern"])     # a test fault: the rule list without one rule
    try:
        publish.check_names(None, {"files": ctx["fixture_files"]}, time.monotonic() + 30)
    except publish.Refused as e:
        raise Fault(f"{e}")
    return f"{len(ctx['fixture_files'])} names, one of each suffix, are names the Hub takes"


def check_words(ctx: dict) -> str:
    import release_check as rc
    notes = [("the fixture's note", ctx["note"])]
    sample = ctx.get("sample_package")
    if sample and os.path.isfile(os.path.join(sample, "update.json")):
        notes.append((f"{sample}/update.json", open(os.path.join(sample, "update.json"), encoding="utf-8").read()))
    for what, text in notes:
        m = rc.INTERNAL_WORDS.search(text)
        if m:
            raise Fault(f"{what} says {m.group(0)!r}: an internal word in a package note would ship (release_check.INTERNAL_WORDS)")
    return f"{len(notes)} package note(s) say nothing internal" + ("" if sample else " (no earlier package given: the fixture's note only)")


def check_stage(ctx: dict) -> str:
    import hf_dataset as hd
    tool = os.path.join(HERE, "hf_dataset.py")
    out = os.path.join(ctx["tmp"], "stage")
    repo = "rehearsal/rehearsal"
    r = subprocess.run([sys.executable, tool, "stage", ctx["pub"], out, "--repo", repo, "--sign", ctx["fixture_key"], "--update", ctx["pkg"], "--test-key"],
                       capture_output=True, text=True, timeout=45, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        raise Fault(f"hf_dataset.py stage refused the fixture: {(r.stderr.strip().splitlines() or r.stdout.strip().splitlines() or ['no message'])[-1][:300]}")
    r = subprocess.run([sys.executable, tool, "check", out, "--pubkey", hd.public_hex(ctx["fixture_key"])],
                       capture_output=True, text=True, timeout=45, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        raise Fault(f"hf_dataset.py check refused the staged fixture: {(r.stderr.strip().splitlines() or r.stdout.strip().splitlines() or ['no message'])[-1][:300]}")
    ctx["stage_out"] = out
    return "staged and checked: signatures, sizes, licences, nothing unlisted, nothing internal"


def check_permissions(ctx: dict) -> str:
    bad, n = [], 0
    roots = list(ctx.get("release_dirs") or []) + ([ctx["stage_out"]] if ctx.get("stage_out") else [])
    for root in roots:
        if not os.path.isdir(root):
            raise Fault(f"{root} is not a folder: the release it should hold is missing")
        for dp, _dirs, fns in os.walk(root):
            for fn in fns:
                p = os.path.join(dp, fn)
                if os.path.islink(p):
                    continue
                n += 1
                if not os.stat(p).st_mode & 0o004:
                    bad.append(p)
    if bad:
        raise Fault(f"{len(bad)} file(s) are not world-readable (the home engine runs as uid 1000 and would refuse the index): {', '.join(bad[:4])}"
                    + (" ..." if len(bad) > 4 else ""))
    return f"{n} files in {len(roots)} folder(s) are world-readable"


def check_token(ctx: dict) -> str:
    tf = ctx.get("token_file")
    if not tf:
        return "not asked (no --token-file: publishing is off)"
    try:
        token = open(tf, encoding="utf-8").read().strip()
    except OSError as e:
        raise Fault(f"the upload token file cannot be read: {e}")
    if not token:
        raise Fault(f"the upload token file {tf} is empty")
    req = urllib.request.Request(ctx["hub"].rstrip("/") + "/api/whoami-v2", headers={"Authorization": f"Bearer {token}", "User-Agent": "logout-search-rehearsal/1"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            doc = json.loads(resp.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise Fault(f"the Hub refuses the upload token (HTTP {e.code}): it was revoked or expired; nothing would be sent")
        return f"WARNING: the Hub answered HTTP {e.code} to the token check: the send step retries"
    except (urllib.error.URLError, OSError, ValueError) as e:
        return f"WARNING: the Hub did not answer the token check ({type(e).__name__}): the send step retries"
    role = ((doc.get("auth") or {}).get("accessToken") or {}).get("role")
    if role == "read":
        raise Fault(f"the upload token is a read token (role read) for {doc.get('name')!r}: it cannot upload")
    return f"the Hub accepts the token for {doc.get('name', '?')!r} (role {role or 'not stated'}); nothing was uploaded"


def check_disk(ctx: dict) -> str:
    seen = []
    for spec in ctx.get("free") or []:
        path, _, gib = spec.rpartition("=")
        if not path or not gib:
            raise Fault(f"--free {spec!r} is not PATH=GIB")
        p = path
        while p and not os.path.exists(p):
            p = os.path.dirname(p)
        have = shutil.disk_usage(p or ".").free / 2**30
        if have < float(gib):
            raise Fault(f"{path}: {have:.1f} GiB free, the daily needs {float(gib):.0f} GiB")
        seen.append(f"{path} {have:.0f} GiB")
    return ", ".join(seen) or "no --free given"


CHECKS = (("code", check_code), ("signing", check_signing), ("fixture", check_fixture), ("names", check_names), ("words", check_words),
          ("stage", check_stage), ("permissions", check_permissions), ("token", check_token), ("disk", check_disk))


def rehearse(code: str, sign: str | None = None, token_file: str | None = None, release_dirs: list | None = None, sample_package: str | None = None,
             free: list | None = None, work: str | None = None, hub: str = HUB, note: str = NOTE, drop_pattern: str | None = None,
             budget: float = BUDGET_S) -> dict:
    """Run every check; returns {ok, signing, checks: [{check, ok, detail, seconds}], seconds}. Never raises for a fault."""
    t0 = time.monotonic()
    tmp = tempfile.mkdtemp(prefix="rehearsal-", dir=work)
    ctx = {"code": os.path.abspath(code), "sign": sign, "token_file": token_file, "release_dirs": release_dirs, "sample_package": sample_package,
           "free": free, "hub": hub, "note": note, "drop_pattern": drop_pattern, "tmp": tmp}
    rows = []
    try:
        for name, fn in CHECKS:
            t = time.monotonic()
            try:
                if name in ("names", "words", "stage") and "pub" not in ctx:
                    raise Fault("not run: the fixture could not be built")
                row = {"check": name, "ok": True, "detail": fn(ctx)}
            except Fault as e:
                row = {"check": name, "ok": False, "detail": str(e)}
            except Exception as e:  # noqa: BLE001 - a check that crashes is a fault: nothing is skipped silently
                row = {"check": name, "ok": False, "detail": f"the check itself failed: {type(e).__name__}: {e}"}
            row["seconds"] = round(time.monotonic() - t, 2)
            rows.append(row)
            log(f"{name}: {'ok' if row['ok'] else 'FAULT'} ({row['seconds']} s) {row['detail']}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    total = time.monotonic() - t0
    if total > budget:
        rows.append({"check": "budget", "ok": False, "detail": f"the rehearsal took {total:.0f} s, over its {budget:.0f} s budget: something it checks is slow", "seconds": round(total, 2)})
    return {"ok": all(r["ok"] for r in rows), "signing": ctx.get("signing_mode"), "checks": rows, "seconds": round(total, 2)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--code", default=os.path.abspath(os.path.join(HERE, "..")), help="the code tree the job runs from (default: this one)")
    r.add_argument("--sign", help="the --sign value of the daily: a key file or signer:CONF (default: a test key, and the report says so)")
    r.add_argument("--token-file", help="the Hub upload token (only when publishing is on)")
    r.add_argument("--release-dir", action="append", default=[], help="a release folder whose files must all be world-readable (repeatable)")
    r.add_argument("--sample-package", help="the newest earlier update package: its notes get the words check too")
    r.add_argument("--free", action="append", default=[], metavar="PATH=GIB")
    r.add_argument("--work", help="where the fixture is made (default: the temp dir)")
    r.add_argument("--hub", default=HUB)
    r.add_argument("--note", default=NOTE, help="the fixture package's note (a test plants a forbidden word here)")
    r.add_argument("--drop-binary-pattern", metavar="GLOB", help="a test fault: the Hub's binary rules without this one (e.g. '*.fieldnorm')")
    r.add_argument("--budget", type=float, default=BUDGET_S)
    a = ap.parse_args(argv)
    rep = rehearse(a.code, a.sign, a.token_file, a.release_dir, a.sample_package, a.free, a.work, a.hub, a.note, a.drop_binary_pattern, a.budget)
    for row in rep["checks"]:
        if not row["ok"]:
            print(f"rehearsal REFUSED: {row['check']}: {row['detail']}", file=sys.stderr, flush=True)
    print(json.dumps(rep, sort_keys=True))
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
