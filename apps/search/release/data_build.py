#!/usr/bin/env python3
"""One command for a full data release: the pipeline, the data checks every release passes, the daily chain.

    data_build.py full --release ID --previous ID --previous-root DIR --previous-publish DIR --work DIR
                       --inputs-lock FILE --models-lock FILE [--inputs-root DIR] [--models-dir DIR]
                       [--daily-root DIR [--apply-rebase]] [--to STAGE] [--dry-run]

It runs, in this order, and stops at the first that fails:
  1. build/pipeline.py build/release.toml run   (verifies the pinned inputs against their locks, then every stage with its own check)
  2. release/data_checks.py                     (the checks the daily job runs too: sqlguard on every file, regdiff against the
                                                 previous release with the types that may not move, release check --tranco-free)
  3. with --daily-root: release/rebase_daily.py check, or apply with --apply-rebase   (the daily chain continues on this release)
Publishing is NOT part of it: `release/publish.py run full ...` is the one publish command (daily and full both call it) and
the order stays: acceptance on the build box, beta for a day, then stable. --dry-run prints the three commands and runs none.

Nothing here names a machine: where the inputs are is --inputs-root / --models-dir (or release.toml's defaults), where the
daily chain lives is --daily-root.
"""
from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SEARCH = os.path.dirname(HERE)
PIPE = os.path.join(SEARCH, "build", "pipeline.py")
TOML = os.path.join(SEARCH, "build", "release.toml")


def commands(a) -> list[list[str]]:
    sets = {"release": a.release, "previous": a.previous, "previous_root": a.previous_root, "previous_publish": a.previous_publish,
            "inputs_lock": a.inputs_lock, "models_lock": a.models_lock}
    if a.inputs_root:
        sets["inputs_root"] = a.inputs_root
    if a.models_dir:
        sets["models_dir"] = a.models_dir
    run = [sys.executable, PIPE, TOML, "--work", a.work] + [x for k, v in sets.items() for x in ("--set", f"{k}={v}")]
    run += ["run"] + (["--to", a.to] if a.to else ["--to", "assemble"])
    rel = os.path.join(a.work, "stages", a.to or "assemble", "current", "release")
    checks = [sys.executable, os.path.join(HERE, "data_checks.py"), "run", rel, "--previous", a.previous_root,
              "--unchanged", a.unchanged]
    out = [run, checks]
    if a.daily_root:
        out.append([sys.executable, os.path.join(HERE, "rebase_daily.py"), "apply" if a.apply_rebase else "check", "--root", a.daily_root, "--release", rel])
    return out


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("full")
    for k in ("release", "previous", "previous-root", "previous-publish", "work", "inputs-lock", "models-lock"):
        f.add_argument("--" + k, required=True)
    f.add_argument("--inputs-root"); f.add_argument("--models-dir"); f.add_argument("--to", help="stop after this stage (default: assemble)")
    f.add_argument("--unchanged", default="wiki,place,account,youtube,stock,link",
                   help="the registry types that may not move against the previous release (release.toml registry_unchanged)")
    f.add_argument("--daily-root"); f.add_argument("--apply-rebase", action="store_true"); f.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    if a.apply_rebase and not a.daily_root:
        ap.error("--apply-rebase needs --daily-root")
    for n, cmd in enumerate(commands(a), 1):
        print(f"[data-build {n}] {shlex.join(cmd)}", flush=True)
        if a.dry_run:
            continue
        rc = subprocess.run(cmd).returncode
        if rc:
            print(f"[data-build {n}] failed with exit {rc}: stopping", file=sys.stderr)
            return rc
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
