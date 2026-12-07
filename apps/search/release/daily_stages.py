#!/usr/bin/env python3
"""daily_stages.py: the daily Wikipedia refresh as stages with a durable marker each (phase 1.2).

A stage is a named step with declared INPUTS (their identity, not their bytes: a manifest's own sha256, a small file's digest, a
setting) and declared OUTPUTS (paths this stage alone writes). It is skipped when its marker says it finished with the same key:

    key     sha256 of the stage's name, its inputs' identity, and the keys of the stages it comes after (so a change anywhere
            upstream invalidates everything below it, with no whole-release hashing: the identity of a release is its
            manifest's sha256, which already lists every file's hash)
    marker  <dir>/<name>.json  {name, key, result, seconds, commit, finished}, written atomically AFTER the stage's outputs are
            complete. No marker = the stage did not finish: its outputs are removed and it runs again.
    ledger  <dir>/ledger.jsonl one line per call: ran or hit, the key, the seconds and the day's changed-row count, so a stage meant
            to follow the day's change can be seen to follow the release size instead (invariant 1)

Why not build/pipeline.py (the full-release runner): its stage output is a folder of files copied under a key, and a hit means
hashing those outputs. Here the outputs are 18 GB release folders that must be edited in place and renamed, and the point is to hash
nothing. Same idea (key = inputs + upstream, marker = done), a different cost model.

The commit is recorded in the marker but is NOT in the key: the usual retry follows a code fix, and a fix to the failing stage must
not redo the stages before it. A fix that changes what an earlier stage writes needs `--force-stage NAME` (that stage and everything
below it run again).

Faults for tests and rehearsals (environment):
    WIKI_DAILY_STOP_AFTER=NAME   raise StageInjected right after NAME's marker is written ("kill the run after each stage")
    WIKI_DAILY_CRASH_IN=NAME     os._exit(137) after NAME's function finished and before its marker: outputs without a marker
    WIKI_DAILY_DELAY_IN=NAME:SEC NAME first waits SEC seconds in a child process (a slow stage that a failing neighbour must be able to stop)
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time

SCHEMA = 1
BIG_FILE = 256 << 20          # a file over this is identified by size and mtime, not read


class StageInjected(RuntimeError):
    """The test fault WIKI_DAILY_STOP_AFTER: the run is cut off after a stage finished."""


class StageFailed(RuntimeError):
    pass


def sign_spec(sign: str) -> str:
    """The --sign value for a child process: a key file path is made absolute; `signer:CONF` (the signer box) is passed as is
    (abspath turned it into /cwd/signer:CONF and the package was never signed: day 20261124 on indexhost). wiki_daily._sign_spec is this."""
    return sign if sign.startswith("signer:") else os.path.abspath(sign)


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def ident_file(path: str | None) -> str | None:
    """Identity of one input file: its content digest (size and mtime above BIG_FILE). None when it is not there."""
    if not path or not os.path.isfile(path):
        return None
    st = os.stat(path)
    return sha256_file(path) if st.st_size <= BIG_FILE else f"big:{st.st_size}:{st.st_mtime_ns}"


def ident_dir(path: str | None) -> str | None:
    """Identity of a small input folder (a change set, a vectors folder): every file's relative name, size and digest."""
    if not path or not os.path.isdir(path):
        return None
    rows = []
    for dp, dirs, fns in os.walk(path):
        dirs.sort()
        for fn in sorted(fns):
            p = os.path.join(dp, fn)
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            rows.append([os.path.relpath(p, path), os.path.getsize(p), ident_file(p)])
    return sha256_bytes(json.dumps(rows, sort_keys=True).encode())


def _jsonable(o):
    if isinstance(o, (set, frozenset)):
        return sorted(o)
    if isinstance(o, bytes):
        return o.hex()
    raise TypeError(f"{type(o).__name__} is not JSON serialisable")


def dumps(o) -> str:
    return json.dumps(o, sort_keys=True, default=_jsonable)


def write_atomic(path: str, text: str) -> None:
    tmp = f"{path}.tmp-{os.getpid()}-{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def remove_path(p: str) -> None:
    if os.path.islink(p) or os.path.isfile(p):
        os.unlink(p)
    elif os.path.isdir(p):
        shutil.rmtree(p)


# ------------------------------------------------------------------------------------------------ child processes
class Procs:
    """The child processes of a run, each in its own process group, so one failing stage can stop the others."""

    def __init__(self):
        self._lock = threading.Lock()
        self._live: dict[int, subprocess.Popen] = {}
        self.cancelled = False

    def run(self, cmd: list[str], env: dict | None = None) -> str:
        merged = dict(os.environ)
        if env:
            merged.update(env)
        with self._lock:
            if self.cancelled:
                raise StageFailed("cancelled: another stage failed")
            p = subprocess.Popen(cmd, env=merged, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
            self._live[p.pid] = p
        try:
            out, err = p.communicate()
        finally:
            with self._lock:
                self._live.pop(p.pid, None)
        if p.returncode != 0:
            if self.cancelled:
                raise StageFailed("cancelled: another stage failed")
            tail = (err or out or "").strip()[-1200:]
            raise RuntimeError(f"command failed ({p.returncode}): {' '.join(cmd)}\n{tail}")
        return out

    def cancel(self) -> int:
        """Stop every live child (SIGTERM to its group, SIGKILL after 5 s). Returns how many were live."""
        with self._lock:
            self.cancelled = True
            live = list(self._live.values())
        for p in live:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        t_end = time.time() + 5
        for p in live:
            while p.poll() is None and time.time() < t_end:
                time.sleep(0.05)
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        return len(live)


# ------------------------------------------------------------------------------------------------ the runner
class Stages:
    def __init__(self, directory: str, commit: str | None = None, force: tuple | list = (), log=None, rows: int | None = None):
        self.dir = os.path.abspath(directory)
        os.makedirs(self.dir, exist_ok=True)
        self.commit = commit or os.environ.get("LOGOUT_PIPELINE_COMMIT") or None
        self.force = set(force or ())
        self.log = log or (lambda m: print(m, flush=True))
        self.rows = rows
        self.keys: dict[str, str] = {}
        self.results: dict[str, dict] = {}
        self.status: dict[str, str] = {}
        self.order: list[str] = []
        self.procs = Procs()
        self._lock = threading.Lock()
        self._forced_below: set[str] = set()

    # -- files
    def marker_path(self, name: str) -> str:
        return os.path.join(self.dir, f"{name}.json")

    def read_marker(self, name: str) -> dict | None:
        try:
            with open(self.marker_path(name), encoding="utf-8") as f:
                m = json.load(f)
        except (OSError, ValueError):
            return None
        return m if isinstance(m, dict) and m.get("schema") == SCHEMA else None

    def started(self) -> bool:
        """True when this folder has seen a stage run at all (something here made whatever is next to it)."""
        return os.path.exists(os.path.join(self.dir, "ledger.jsonl")) or any(f.endswith(".json") for f in os.listdir(self.dir))

    def ledger(self, **row) -> None:
        row.update({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "rows": self.rows})
        with self._lock, open(os.path.join(self.dir, "ledger.jsonl"), "a", encoding="utf-8") as f:
            f.write(dumps(row) + "\n")

    def entries(self) -> list[dict]:
        p = os.path.join(self.dir, "ledger.jsonl")
        if not os.path.exists(p):
            return []
        return [json.loads(ln) for ln in open(p, encoding="utf-8") if ln.strip()]

    # -- the one call
    def key_of(self, name: str, inputs: dict | None, after: tuple | list) -> str:
        doc = {"schema": SCHEMA, "stage": name, "inputs": inputs or {}, "after": {a: self.keys[a] for a in after}}
        return sha256_bytes(dumps(doc).encode())

    def run(self, name: str, fn, inputs: dict | None = None, after: tuple | list = (), outputs: tuple | list = (), once: bool = False) -> dict:
        """Run `fn()` (-> a JSON-able dict) unless a marker with the same key says it finished. A miss removes `outputs` first
        (an output may be (path, guard): removed only when guard(path) is true).
        once=True: a stage that changes something outside the release (the answers store, a pointer file). It is not redone because a stage
        before it was forced; only its own inputs changing, or --force-stage naming it, runs it again."""
        for a in after:
            if a not in self.keys:
                raise StageFailed(f"stage {name} comes after {a}, which has not run")
        key = self.key_of(name, inputs, after)
        forced = name in self.force or (not once and any(a in self._forced_below for a in after))
        m = self.read_marker(name)
        if m and m.get("key") == key and not forced:
            with self._lock:
                self.keys[name] = key
                self.results[name] = m["result"]
                self.order.append(name)
                self.status[name] = "hit"
            self.ledger(stage=name, status="hit", key=key[:16], seconds=0.0)
            self.log(f"stage {name}: finished before (key {key[:12]}), skipped")
            return m["result"]
        if forced:
            self._forced_below.add(name)
        if m:
            os.unlink(self.marker_path(name))                      # its key moved: it is not finished any more
        for p in outputs:                                          # what a run that died left: never trusted
            if isinstance(p, tuple):                               # (path, guard): a folder at a FINAL name is removed only when the guard says this run wrote it
                p, guard = p
                if os.path.lexists(p) and not guard(p):
                    raise StageFailed(f"stage {name}: refusing to remove {p}: nothing in {self.dir} says this run wrote it")
            remove_path(p)
        t0 = time.time()
        self.log(f"stage {name}: running (key {key[:12]})")
        delay = os.environ.get("WIKI_DAILY_DELAY_IN", "")      # a test fault: a slow child process (it can be cancelled) before the stage's own work
        if delay.partition(":")[0] == name and delay.partition(":")[2]:
            self.procs.run(["sleep", delay.partition(":")[2]])
        result = fn()
        if os.environ.get("WIKI_DAILY_CRASH_IN") == name:
            os._exit(137)
        result = json.loads(dumps(result if result is not None else {}))
        seconds = round(time.time() - t0, 2)
        write_atomic(self.marker_path(name), dumps({"schema": SCHEMA, "name": name, "key": key, "result": result, "seconds": seconds,
                                                    "commit": self.commit, "finished": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}))
        with self._lock:
            self.keys[name] = key
            self.results[name] = result
            self.order.append(name)
            self.status[name] = "ran"
        self.ledger(stage=name, status="ran", key=key[:16], seconds=seconds)
        self.log(f"stage {name}: done in {seconds} s")
        if os.environ.get("WIKI_DAILY_STOP_AFTER") == name:
            raise StageInjected(f"WIKI_DAILY_STOP_AFTER={name}: the run is cut off after {name}")
        return result

    def run_group(self, stages: list[dict], workers: int = 1) -> dict:
        """Independent stages side by side, `workers` at a time (1 = one after the other, in the order given).
        stages: [stage | [stage, stage, ...]]: a list is a chain, run in order by one worker (a stage that needs the one before it). The first failure cancels the others (their child processes are killed)
        and is raised ONCE; the others' errors, which are our own cancellations, are not reported. Stages already finished
        stay finished (their markers are on disk), so a rerun redoes only the one that failed and the ones it stopped."""
        chains = [c if isinstance(c, list) else [c] for c in stages]
        if workers <= 1 or len(chains) <= 1:
            return {s["name"]: self.run(**s) for c in chains for s in c}
        from concurrent.futures import ThreadPoolExecutor, as_completed
        first: list = []
        results: dict = {}
        self.procs = Procs()                                       # a fresh set: an earlier group's cancel must not leak in

        def one(chain):
            got = {}
            for s in chain:
                try:
                    got[s["name"]] = self.run(**s)
                except BaseException as e:  # noqa: BLE001 - recorded, then raised once below
                    with self._lock:
                        if not first:
                            first.append((s["name"], e))
                            self.log(f"stage {s['name']} FAILED: {e}; stopping the stages beside it")
                    self.procs.cancel()
                    raise
            return got
        with ThreadPoolExecutor(max_workers=min(workers, len(chains))) as ex:
            futs = [ex.submit(one, c) for c in chains]
            for f in as_completed(futs):
                try:
                    results.update(f.result())
                except BaseException:  # noqa: BLE001
                    pass
        if first:
            name, err = first[0]
            if isinstance(err, StageInjected):
                raise err
            raise StageFailed(f"stage {name} failed: {err}") from err
        return results


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "ledger":
        for row in Stages(argv[1]).entries():
            print(f"{row['at']} {row['stage']:<14} {row['status']:<4} {row['seconds']:>8} s  rows={row.get('rows')}")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
