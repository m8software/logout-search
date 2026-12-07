#!/usr/bin/env python3
"""The short acceptance of a daily data release before it goes to beta: two numbers with thresholds, not a report.

    daily_acceptance.py run     --old-url URL --new-url URL --release ID --out acceptance.json [--names FILE] [--expect FILE] [--config FILE]
    daily_acceptance.py smoke   --new-url URL --release ID [--changed changed.tsv.gz] [--pool FILE] [--out smoke.json]   (the third check alone)
    daily_acceptance.py require acceptance.json --release ID [--names FILE]
    daily_acceptance.py names   [--out FILE]        regenerate the fixed 2,000-name list (deterministic: sha1 order of the open eval sets)

run asks two engines (the one on the previous release, the one on the new release; any engine that answers /instant) for
  1. the flagged searches (twin/golden/expect.tsv): how many of the enforced names the HOP moved, that is whose card, official
     site or first result differs between the old and the new engine (threshold max_flagged_failures, default 0). How many differ
     from the recorded answer is reported beside it (`vs_recording`) and does not gate: the recording is public's, and a scratch
     engine can differ from it for reasons that are not the data;
  2. the fixed 2,000 names (twin/golden/diff-names.txt): how many of them the two engines answer differently (card title,
     official host, first result host); the number is a percentage (threshold max_diff_pct from acceptance.toml).
  3. the smoke: a sample of names asked of the NEW engine only, 300 from the fixed pool (random, but the same for the same release id)
     and 200 whose article is in the day's change set (--changed: the delta's changed.tsv.gz); ANY server error (5xx) refuses the release, and
     the problem names the names and the exception the engine gave. A daily once shipped 503 for 6% of names ("indonesia") that no
     count of differing answers could see, because both numbers only look at answers the engine gave.
and writes ONE JSON file: both numbers, both thresholds, passed true/false, the names list's sha256, the release id. It exits 1
when it did not pass. `require` is what the publisher runs: the file must exist, name this release, hold the same names list,
and say passed. The facts and the fetch are utility/search-golden.py's own (one extractor for the monitor, the test and this).

The threshold in acceptance.toml is an UNMEASURED PLACEHOLDER (provisional = true; every result says so): the only number on record
is a different quantity (118 of 1,000 stored answers affected by a synthetic delta). It is replaced by the median and the worst of
the first real daily hops once there are some.
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import importlib.util
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
SEARCH = os.path.dirname(HERE)
DEFAULT_NAMES = os.path.join(SEARCH, "twin", "golden", "diff-names.txt")
DEFAULT_EXPECT = os.path.join(SEARCH, "twin", "golden", "expect.tsv")
DEFAULT_CONFIG = os.path.join(HERE, "acceptance.toml")
FORMAT = "acceptance/1"
OPEN_SETS = ("head-brand", "site-nav", "own-title", "wiki-redirect", "account")   # no place sets: those are near one home
N_NAMES = 2000
SMOKE_RANDOM = 300      # names drawn from the pool (~6% of names failed: 300 names miss that with probability 0.94**300 = 1e-8)
SMOKE_CHANGED = 200     # names whose article is in the day's change set: the rows this day wrote are the new code path
SMOKE_SHOW = 10         # names and exceptions quoted in a problem


@functools.lru_cache(maxsize=None)
def golden():
    """utility/search-golden.py of this checkout (or SEARCH_GOLDEN_PY): the extractor the monitor and the golden test use."""
    path = os.environ.get("SEARCH_GOLDEN_PY") or os.path.join(SEARCH, "..", "..", "utility", "search-golden.py")
    if not os.path.isfile(path):
        sys.exit(f"daily_acceptance: {path} is missing: run this from a checkout, or set SEARCH_GOLDEN_PY — refusing")
    spec = importlib.util.spec_from_file_location("search_golden", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def read_names(path: str) -> list[str]:
    return [l.strip() for l in open(path, encoding="utf-8") if l.strip() and not l.startswith("#")]


def names_sha256(path: str) -> str:
    return hashlib.sha256("\n".join(read_names(path)).encode("utf-8")).hexdigest()


def config(path: str) -> dict:
    import tomllib
    c = tomllib.load(open(path, "rb"))["acceptance"]
    for k in ("max_flagged_failures", "max_diff_pct", "max_unreachable_pct"):
        if k not in c:
            sys.exit(f"{path}: [acceptance] lacks {k} — refusing")
    return c


def answer_facts(sg, url: str, names: list[str], workers: int) -> dict:
    def one(n):
        d, _s, err = sg.fetch(url, n)
        return n, (None if d is None else sg.facts(d)), err
    with ThreadPoolExecutor(workers) as ex:
        return {n: (f, err) for n, f, err in ex.map(one, names)}


def changed_titles(path: str) -> list[str]:
    """The titles of the articles a wikidelta change set holds (changed.tsv.gz: kind, page_id, revision, title, ...; kinds change, new, alias_only), sorted."""
    import gzip
    out = set()
    with gzip.open(path, "rt", encoding="utf-8", errors="replace") as f:
        for line in f:
            p = line.split("\t", 4)
            if len(p) > 3 and p[3].strip():
                out.add(p[3].strip())
    return sorted(out)


def smoke_sample(release: str, pool: list[str], changed: list[str], n_random: int = SMOKE_RANDOM, n_changed: int = SMOKE_CHANGED) -> list[str]:
    """Random pool names plus names of the day's changed articles, the same sample for the same release id (a rerun asks the same names)."""
    import random
    rng = random.Random(int(hashlib.sha256(release.encode("utf-8")).hexdigest()[:16], 16))
    picked = rng.sample(sorted(set(pool)), min(n_random, len(set(pool))))
    picked += [c for c in rng.sample(sorted(set(changed)), min(n_changed, len(set(changed)))) if c not in set(picked)]
    return picked


PROBE_TRIES, PROBE_WAIT = 3, 2.0     # an engine that is still warming up, or one timeout on a cold engine, is asked again; a real 5xx is not


def probe_once(url: str, name: str, timeout: int = 30) -> tuple[int | None, str]:
    """-> (HTTP status, what the engine said). status None: no answer at all (the text names the exception). The path is search-golden's own: /instant on an
    engine (GOLDEN_API_PREFIX= empty), /api/instant on the gateway (the default). A 5xx of the engine is {"error": "<exception class name>"}
    (search_api.py: `_send(503, json.dumps({"error": type(e).__name__}))`): the class, not the message; the message is in the engine's log."""
    import urllib.error
    import urllib.parse
    import urllib.request
    q = urllib.parse.urlencode({"q": name, "results": 1, "full": 1})
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}{os.environ.get('GOLDEN_API_PREFIX', '/api')}/instant?{q}", timeout=timeout) as r:
            r.read()
            return r.status, ""
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace").strip().replace("\n", " ")[:300]
        except Exception:                                  # noqa: BLE001 - a body that cannot be read is no reason to lose the status
            body = ""
        return e.code, f"HTTP {e.code} {e.reason}" + (f": {body}" if body else "")
    except Exception as e:                                 # noqa: BLE001 - connection refused, timeout, bad HTTP
        return None, f"{type(e).__name__}: {e}"


def probe(url: str, name: str, timeout: int = 30) -> tuple[int | None, str]:
    """probe_once, again (PROBE_TRIES times, PROBE_WAIT s apart) when the engine gave no answer or said "starting" (503 text/plain: it is not ready, which
    is not a fault of the data). Any other 5xx is final: the same name would fail the same way."""
    import time
    for i in range(PROBE_TRIES):
        st, err = probe_once(url, name, timeout)
        if (st is not None and not (st == 503 and "starting" in err)) or i == PROBE_TRIES - 1:
            return st, err
        time.sleep(PROBE_WAIT)
    return st, err


def smoke(url: str, release: str, pool: list[str], changed: list[str], workers: int = 6, n_random: int = SMOKE_RANDOM, n_changed: int = SMOKE_CHANGED) -> dict:
    """Ask the engine on the staged release a sample of names: -> {"asked", "server_errors": [{name, status, error}], "unreachable": [...], ...}. The
    4xx answers (a name the engine rejects) are not a fault of the data; a 5xx, or no answer at all, is."""
    names = smoke_sample(release, pool, changed, n_random, n_changed)
    with ThreadPoolExecutor(workers) as ex:
        got = list(ex.map(lambda n: (n, *probe(url, n)), names))
    errs = [{"name": n, "status": st, "error": e} for n, st, e in got if st is not None and st >= 500]
    down = [{"name": n, "error": e} for n, st, e in got if st is None]
    return {"asked": len(names), "from_pool": min(n_random, len(set(pool))), "from_change_set": len(names) - min(n_random, len(set(pool))),
            "server_errors": errs, "unreachable": down}


def smoke_problems(sm: dict) -> list[str]:
    out = []
    if sm["server_errors"]:
        e = sm["server_errors"]
        out.append(f"smoke: {len(e)} of {sm['asked']} sampled names got a server error: " + "; ".join(f"{x['name']!r}: {x['error']}" for x in e[:SMOKE_SHOW])
                   + (f"; and {len(e) - SMOKE_SHOW} more" if len(e) > SMOKE_SHOW else ""))
    if sm["unreachable"]:
        e = sm["unreachable"]
        out.append(f"smoke: {len(e)} of {sm['asked']} sampled names got no answer: " + "; ".join(f"{x['name']!r}: {x['error']}" for x in e[:SMOKE_SHOW]))
    if sm["asked"] == 0:
        out.append("smoke: no names were asked (empty pool and change set)")
    return out


def run(a) -> int:
    sg = golden()
    cfg = config(a.config)
    names = read_names(a.names)
    exp = [r for r in sg.read_expect(a.expect) if r["status"] == "ok"]
    every = sorted(set(names) | {r["name"] for r in exp})
    new = answer_facts(sg, a.new_url, every, a.workers)
    old = answer_facts(sg, a.old_url, every, a.workers)
    flagged, vs_recording = [], 0
    for r in exp:
        fo, fn = old[r["name"]][0], new[r["name"]][0]
        if fn != (r["card"], r["site"], r["first"]):
            vs_recording += 1
        if fo != fn:                 # moved by the hop (an unreachable engine counts: it must not read as no change)
            flagged.append({"name": r["name"], "old": None if fo is None else list(fo), "new": None if fn is None else list(fn)})
    unreachable = [n for n in names if old[n][0] is None or new[n][0] is None]
    compared = [n for n in names if n not in set(unreachable)]
    changed = [n for n in compared if old[n][0] != new[n][0]]
    pct = 100.0 * len(changed) / len(compared) if compared else 100.0
    unreach_pct = 100.0 * len(unreachable) / len(names) if names else 100.0
    problems = []
    sm = smoke(a.new_url, a.release, every if not a.pool else read_names(a.pool), changed_titles(a.changed) if a.changed else [], a.workers)
    problems += smoke_problems(sm)
    if len(flagged) > cfg["max_flagged_failures"]:
        problems.append(f"{len(flagged)} flagged searches moved between the two releases (limit {cfg['max_flagged_failures']})")
    if pct > cfg["max_diff_pct"]:
        problems.append(f"{pct:.2f} % of the {len(compared)} fixed names answer differently (limit {cfg['max_diff_pct']} %)")
    if unreach_pct > cfg["max_unreachable_pct"]:
        problems.append(f"{unreach_pct:.2f} % of the names could not be fetched (limit {cfg['max_unreachable_pct']} %)")
    res = {"format": FORMAT, "release": a.release, "passed": not problems, "problems": problems,
           "provisional": bool(cfg.get("provisional", True)), "basis": cfg.get("basis", ""),
           "flagged": {"checked": len(exp), "failed": len(flagged), "limit": cfg["max_flagged_failures"], "vs_recording": vs_recording, "first": flagged[:20]},
           "diff": {"names": len(names), "compared": len(compared), "changed": len(changed), "pct": round(pct, 3),
                    "limit_pct": cfg["max_diff_pct"], "unreachable": len(unreachable), "examples": changed[:20]},
           "smoke": sm, "names_sha256": names_sha256(a.names)}
    tmp = a.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(res, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, a.out)
    print(json.dumps({"stage": "daily-acceptance", "release": a.release, "passed": res["passed"], "flagged_failed": len(flagged),
                      "diff_pct": res["diff"]["pct"], "limit_pct": cfg["max_diff_pct"], "provisional": res["provisional"], "problems": problems}))
    return 0 if res["passed"] else 1


def require(path: str, release: str, names: str = DEFAULT_NAMES) -> list[str]:
    """What the publisher asks: [] when the file says this release passed on this names list, else the reasons."""
    try:
        r = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError) as e:
        return [f"acceptance: {path} is unreadable ({e}): run daily_acceptance.py run for {release}"]
    out = []
    if r.get("format") != FORMAT:
        out.append(f"acceptance: {path} has format {r.get('format')!r}, expected {FORMAT!r}")
    if r.get("release") != release:
        out.append(f"acceptance: {path} is for {r.get('release')!r}, not {release!r}")
    if r.get("names_sha256") != names_sha256(names):
        out.append(f"acceptance: {path} was made with another fixed names list than {names}")
    if not isinstance(r.get("smoke"), dict) or not r["smoke"].get("asked"):
        out.append(f"acceptance: {path} has no smoke of the new release (a sample of names asked of its engine)")
    if not r.get("passed"):
        out.append("acceptance did not pass: " + "; ".join(r.get("problems") or ["no reason recorded"]))
    return out


def make_names(out: str) -> int:
    pool = []
    for s in OPEN_SETS:
        rows = [l.split("\t")[0].strip() for l in open(os.path.join(SEARCH, "tools", "evalsets", "open", s + ".tsv"), encoding="utf-8")][1:]
        pool.append(sorted({r for r in rows if r}, key=lambda n: hashlib.sha1(n.encode("utf-8")).hexdigest()))
    names, seen = [], set()
    for i in range(max(map(len, pool))):          # the sets in turn, each in sha1 order, until N_NAMES distinct names
        for rows in pool:
            if i < len(rows) and len(names) < N_NAMES and rows[i].lower() not in seen:
                seen.add(rows[i].lower())
                names.append(rows[i])
    with open(out, "w", encoding="utf-8") as f:
        f.write("# The fixed names of the daily acceptance, one a line. Generated by `daily_acceptance.py names` from the open eval sets "
                f"{', '.join(OPEN_SETS)}: in turn, each in sha1 order (no place sets), until {N_NAMES}. Changing this file changes what the threshold means.\n")
        f.write("\n".join(names) + "\n")
    print(f"{len(names)} names -> {out}")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--old-url", required=True); r.add_argument("--new-url", required=True); r.add_argument("--release", required=True)
    r.add_argument("--out", required=True); r.add_argument("--names", default=DEFAULT_NAMES); r.add_argument("--expect", default=DEFAULT_EXPECT)
    r.add_argument("--config", default=DEFAULT_CONFIG); r.add_argument("--workers", type=int, default=6)
    r.add_argument("--changed", help="the day's changed.tsv.gz: the smoke asks names of its articles"); r.add_argument("--pool", help="the smoke's name pool (default: the fixed names and the flagged ones)")
    m = sub.add_parser("smoke")
    m.add_argument("--new-url", required=True); m.add_argument("--release", required=True); m.add_argument("--changed"); m.add_argument("--pool", default=DEFAULT_NAMES)
    m.add_argument("--out"); m.add_argument("--workers", type=int, default=6)
    q = sub.add_parser("require")
    q.add_argument("file"); q.add_argument("--release", required=True); q.add_argument("--names", default=DEFAULT_NAMES)
    n = sub.add_parser("names")
    n.add_argument("--out", default=DEFAULT_NAMES)
    a = ap.parse_args(argv)
    if a.cmd == "run":
        return run(a)
    if a.cmd == "names":
        return make_names(a.out)
    if a.cmd == "smoke":
        sm = smoke(a.new_url, a.release, read_names(a.pool), changed_titles(a.changed) if a.changed else [], a.workers)
        problems = smoke_problems(sm)
        if a.out:
            with open(a.out, "w", encoding="utf-8") as f:
                json.dump({"release": a.release, "passed": not problems, "problems": problems, "smoke": sm}, f, indent=1, sort_keys=True)
                f.write("\n")
        print(json.dumps({"stage": "daily-smoke", "release": a.release, "asked": sm["asked"], "server_errors": len(sm["server_errors"]), "problems": problems}))
        return 1 if problems else 0
    errs = require(a.file, a.release, a.names)
    for e in errs:
        print(e, file=sys.stderr)
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
