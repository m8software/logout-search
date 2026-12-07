#!/usr/bin/env python3
"""The beta gate: may this exact version go from beta to stable?

Beta is our own boxes only (owner 2026-11-24): buildbox (a real install on channel beta) and indexhost's home engine. Each box
REPORTS the way an install already records itself: the self-test every update runs (installer/selftest.py through
autoupdate.py) is stored in <data>/state/autoupdate.json as

    {"channel": "beta", "last_check": T, "selftest": {"ok": true, "kind": "data|lists|program", "at": T,
                                                       "release": "<data release>", "lists_version": "<answers version>",
                                                       "program": "0.4.53", "checks": [...]}}

A box that is not an install (indexhost's home engine) writes the same thing as a small report file with `write-report`
({"schema": "beta-report/1", "box", "at", "channel": "beta", "selftest": {...as above...}}). `check` reads each box's record
(file, or a command over ssh whose stdout is the JSON) and answers for ONE version:

    data  VERSION  the box's self-test passed ON that data release (selftest.release == VERSION)
    lists VERSION  the box's self-test passed holding that answers version (selftest.lists_version == VERSION)

and refuses (exit 2, every reason printed) when any required box is missing, not on channel beta, silent for longer than
--max-age-hours, red, or green for a different version. There is no "skip a box" switch: a box that cannot report blocks the
promotion until it does (or the owner edits the box list on purpose). `publish.py promote` runs this before it moves a pointer.

    beta_gate.py check data|lists VERSION [--fleet fleet.toml | --box NAME=SPEC ...] [--max-age-hours 36]
    beta_gate.py write-report --box NAME --out FILE --selftest-ok|--selftest-fail [--release R] [--lists-version V] [--program P]

SPEC is `file:PATH` or `cmd:COMMAND` (run through the shell; stdout is the JSON: `ssh buildbox type ...`). Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_AGE_H = 36.0
SCHEMA = "beta-report/1"


class GateError(Exception):
    """The gate could not be evaluated (bad arguments, no box list)."""


def parse_boxes(specs: list) -> list:
    out = []
    for s in specs:
        name, _, spec = s.partition("=")
        if not name or not spec or not spec.startswith(("file:", "cmd:")):
            raise GateError(f"--box {s!r} is NAME=file:PATH or NAME=cmd:COMMAND")
        out.append({"name": name, "spec": spec})
    return out


def boxes_from_fleet(path: str) -> list:
    """[beta] boxes of fleet.toml: [[beta.box]] name, and either `file` or `cmd` (`${var:NAME}` is filled from fleet-local.toml like the rest)."""
    sys.path.insert(0, os.path.join(HERE, "..", "fleet"))
    import fleet
    cfg = fleet.load(path, fleet.DEFAULT_LOCAL)
    beta = cfg.get("beta") or {}
    rows = beta.get("box") or []
    if not rows:
        raise GateError(f"{path} has no [[beta.box]]: name the boxes whose self-tests gate a promotion")
    out = []
    for b in rows:
        spec = ("file:" + b["file"]) if b.get("file") else ("cmd:" + b["cmd"]) if b.get("cmd") else ""
        if not b.get("name") or not spec:
            raise GateError(f"{path}: a [[beta.box]] needs name and file or cmd")
        out.append({"name": b["name"], "spec": spec})
    return out


def max_age_from_fleet(path: str):
    try:
        sys.path.insert(0, os.path.join(HERE, "..", "fleet"))
        import fleet
        return float((fleet.load(path, fleet.DEFAULT_LOCAL).get("beta") or {}).get("max_age_hours") or 0) or None
    except Exception:  # noqa: BLE001
        return None


def read_box(spec: str, runner=subprocess.run) -> dict:
    """The box's JSON document. Raises GateError saying why it could not be read."""
    kind, _, arg = spec.partition(":")
    try:
        if kind == "file":
            with open(arg, encoding="utf-8") as f:
                text = f.read()
        else:
            p = runner(arg, shell=True, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
            if p.returncode != 0:
                raise GateError(f"{arg!r} exited {p.returncode}: {(p.stderr or '').strip()[-200:]}")
            text = p.stdout
        doc = json.loads(text)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        raise GateError(f"cannot read the report ({type(e).__name__}: {e})")
    if not isinstance(doc, dict):
        raise GateError("the report is not a JSON object")
    return doc


def judge(name: str, doc: dict, kind: str, version: str, now: float, max_age_s: float) -> str:
    """"" when this box is green for exactly this version, else why not (one line)."""
    st = doc.get("selftest")
    if not isinstance(st, dict):
        return f"{name}: no self-test recorded"
    seen = doc.get("at") if doc.get("schema") == SCHEMA else doc.get("last_check")
    if not isinstance(seen, (int, float)):
        return f"{name}: the report has no time of its last check"
    age = now - float(seen)
    if age > max_age_s:
        return f"{name}: last heard from {age / 3600:.0f} h ago (limit {max_age_s / 3600:.0f} h)"
    if (doc.get("channel") or "stable") != "beta":
        return f"{name}: is on channel {doc.get('channel') or 'stable'!r}, not beta: its result says nothing about beta"
    if st.get("ok") is not True:
        return f"{name}: self-test FAILED ({st.get('kind') or '?'})"
    if kind == "data":
        if st.get("release") != version:
            return f"{name}: self-test passed on release {st.get('release')!r}, not {version}"
    else:
        if st.get("lists_version") != version:
            return f"{name}: self-test passed holding answers {st.get('lists_version')!r}, not {version}"
    return ""


def evaluate(kind: str, version: str, boxes: list, max_age_h: float = MAX_AGE_H, now: float | None = None, runner=subprocess.run) -> dict:
    now = time.time() if now is None else now
    bad, good = [], []
    for b in boxes:
        try:
            doc = read_box(b["spec"], runner)
        except GateError as e:
            bad.append(f"{b['name']}: {e}")
            continue
        why = judge(b["name"], doc, kind, version, now, max_age_h * 3600)
        (bad if why else good).append(why or f"{b['name']}: green for {kind} {version}")
    if not boxes:
        bad.append("no beta box is named: nothing can vouch for this version")
    return {"kind": kind, "version": version, "ok": not bad, "green": good, "refused": bad}


def evaluate_any(kind: str, versions: list, boxes: list, max_age_h: float = MAX_AGE_H, now: float | None = None, runner=subprocess.run) -> dict:
    """The gate for a release that is not the beta head any more: a box is green when its self-test passed on versions[0] OR on any
    later release that builds on it (versions[1:], oldest first: the daily chain ends at the head, and a box that applied it passed through
    versions[0]). A box still on an EARLIER release than versions[0], or silent, or red, is not green. One report is read per box."""
    now = time.time() if now is None else now
    bad, good = [], []
    for b in boxes:
        try:
            if b.get("error"):                      # a caller that read the box once for several versions hands over what it got
                raise GateError(b["error"])
            doc = b["doc"] if "doc" in b else read_box(b["spec"], runner)
        except GateError as e:
            bad.append(f"{b['name']}: {e}")
            continue
        whys = [judge(b["name"], doc, kind, v, now, max_age_h * 3600) for v in versions]
        if "" in whys:
            good.append(f"{b['name']}: green for {kind} {versions[whys.index('')]}" + ("" if whys[0] == "" else f" (a later release that builds on {versions[0]})"))
        else:
            bad.append(whys[0])
    if not boxes:
        bad.append("no beta box is named: nothing can vouch for this version")
    return {"kind": kind, "version": versions[0], "accepted": versions, "ok": not bad, "green": good, "refused": bad}


def write_report(box: str, out: str, ok: bool, release=None, lists_version=None, program=None, now: float | None = None) -> dict:
    now = int(time.time() if now is None else now)
    doc = {"schema": SCHEMA, "box": box, "at": now, "channel": "beta", "last_check": now,
           "selftest": {"ok": bool(ok), "kind": "engine", "at": now, "release": release, "lists_version": lists_version, "program": program},
           # the same three in the shape of `autoupdate status`, so train.py beta-check reads this file like an install's record
           "data": {"release": release}, "lists_result": {"version": lists_version}, "program": {"version": program}}
    tmp = out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=1, sort_keys=True)
    os.replace(tmp, out)
    return doc


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("kind", choices=("data", "lists"))
    c.add_argument("version")
    c.add_argument("--fleet", default=os.path.join(HERE, "..", "fleet", "fleet.toml"))
    c.add_argument("--box", action="append", default=[], help="NAME=file:PATH or NAME=cmd:COMMAND (replaces fleet.toml's [[beta.box]])")
    c.add_argument("--max-age-hours", type=float)
    w = sub.add_parser("write-report")
    w.add_argument("--box", required=True)
    w.add_argument("--out", required=True)
    g = w.add_mutually_exclusive_group(required=True)
    g.add_argument("--selftest-ok", action="store_true")
    g.add_argument("--selftest-fail", action="store_true")
    w.add_argument("--release")
    w.add_argument("--lists-version")
    w.add_argument("--program")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "write-report":
            print(json.dumps(write_report(a.box, a.out, a.selftest_ok, a.release, a.lists_version, a.program), sort_keys=True))
            return 0
        boxes = parse_boxes(a.box) if a.box else boxes_from_fleet(a.fleet)
        age = a.max_age_hours or (None if a.box else max_age_from_fleet(a.fleet)) or MAX_AGE_H
        res = evaluate(a.kind, a.version, boxes, age)
    except GateError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    print(json.dumps(res, indent=1))
    for ln in res["refused"]:
        print(f"refused: {ln}", file=sys.stderr)
    return 0 if res["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
