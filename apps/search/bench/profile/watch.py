#!/usr/bin/env python3
"""Observe-only profiler for the builder loop's rebuild stage (track).

Waits until a hop whose id matches --new-regex is in its rebuild phase (stages/carry.json written, no DONE file), then every --every seconds takes one
round into <out>/<hop>/<UTC stamp>/: py-spy samples (60 s, 50 Hz, --nonblocking: the target is never paused) of every python process in the builder
containers (search-build, search-build-gpu*) and of the loop driver, three py-spy dumps (idle threads included), and 60 s of pidstat / iostat / nvidia-smi dmon.
Stops when the hop's DONE file appears, the hop fails, or --max-hours after the first round. Changes nothing it observes: no signals, no writes outside <out>.
  watch.py --probe        print the state (NO_HOP | WAITING | ACTIVE | DONE | FAILED) and exit
  watch.py --now          take one round now into <out>/_manual/ and exit (rehearsal; honours --container-filter)
"""
import argparse, json, os, re, subprocess, sys, time, threading
from datetime import datetime, timezone

LOOP = "/mnt/nas/logout/search/twin/build/loop"
OUT = "/mnt/nas/logout/search/bench/profile/out"
SPY = "/mnt/nas/logout/search/bench/profile/bin/py-spy"


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg, fh=None):
    line = f"{now()} {msg}"
    print(line, flush=True)
    if fh:
        fh.write(line + "\n"); fh.flush()


def load(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def hop_regex(a):
    """The hop to watch: --new-regex, else $PROFILE_NEW_REGEX, else the hop the loop's status.json names right now (an anchored, escaped match of its id); None while no hop is open."""
    given = a.new_regex or os.environ.get("PROFILE_NEW_REGEX")
    if given:
        return given
    hop = load(os.path.join(a.loop_dir, "status.json")).get("hop")
    return re.escape(hop) + "$" if hop else None


def state(loop_dir, new_re, frm="rebuild"):
    """-> (state, hop). The hop is the newest hop dir whose name matches; ACTIVE = carried and not DONE (the rebuild and the audit that follows it)."""
    hops = os.path.join(loop_dir, "hops")
    if not new_re:
        return "NO_HOP", None
    try:
        names = sorted(h for h in os.listdir(hops) if re.search(new_re, h))
    except OSError:
        return "NO_HOP", None
    if not names:
        return "NO_HOP", None
    hop = names[-1]
    d = os.path.join(hops, hop)
    if os.path.exists(os.path.join(d, "DONE")):
        return "DONE", hop
    st = load(os.path.join(loop_dir, "status.json"))
    if st.get("hop") == hop and st.get("state") in ("failed", "refused"):
        return "FAILED", hop
    if os.path.exists(os.path.join(d, "stages", "carry.json")) or (st.get("hop") == hop and st.get("stage") in ("rebuild", "audit")):
        return "ACTIVE", hop
    if frm == "replay" and os.path.isdir(os.path.join(d, "stages")) and any(re.match(r"sweep-\d+\.json$", f) for f in os.listdir(os.path.join(d, "stages"))):
        return "ACTIVE", hop                       # swept: the replay runs next (or is waiting for the builder's engine)
    return "WAITING", hop


def run(cmd, timeout=30):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def targets(cfilter, extra):
    """python processes (host pids) inside the matching containers, plus the loop driver / finished_build wherever they run."""
    ids = {}
    for line in run(["docker", "ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}"]).splitlines():
        cid, _, name = line.partition(" ")
        if re.search(cfilter, name):
            ids[cid] = name
    out = []
    for line in run(["ps", "-eo", "pid=,pcpu=,args="]).splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        pid, args = int(parts[0]), parts[2]
        if pid == os.getpid():
            continue
        cg = ""
        try:
            cg = open(f"/proc/{pid}/cgroup").read()
        except OSError:
            continue
        cname = next((n for c, n in ids.items() if c in cg), None)
        isdrv = bool(extra and re.search(extra, args) and "py-spy" not in args and "watch.py" not in args)
        if (cname and re.search(r"python", args)) or (isdrv and re.search(r"python", args)):
            script = next((w for w in args.split() if w.endswith(".py")), args.split()[0]).rsplit("/", 1)[-1]
            out.append({"pid": pid, "cpu": float(parts[1]), "container": cname or "driver", "script": script, "args": args[:160]})
    out.sort(key=lambda t: -t["cpu"])
    return out[:24]


def tofile(cmd, path, timeout):
    with open(path, "w") as f:
        try:
            subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as e:
            f.write(f"# {cmd[0]}: {e}\n")


def round_(outdir, a, fh):
    os.makedirs(outdir, exist_ok=True)
    T = targets(a.container_filter, a.extra_match)
    with open(os.path.join(outdir, "targets.tsv"), "w") as f:
        for t in T:
            f.write(f"{t['pid']}\t{t['container']}\t{t['script']}\t{t['cpu']}\t{t['args']}\n")
    log(f"round {outdir}: {len(T)} python processes", fh)
    S = a.sample
    th = []
    for t in T:
        label = f"{t['container']}__{t['script']}__{t['pid']}"
        th.append(threading.Thread(target=tofile, args=(
            [SPY if a.spy is None else a.spy, "record", "--nonblocking", "--rate", str(a.rate), "-d", str(S), "-f", "raw", "-o", os.path.join(outdir, f"spy-{label}.raw"), "-p", str(t["pid"])],
            os.path.join(outdir, f"spy-{label}.log"), S + 60)))
    n = max(1, S // 5)
    sysc = [(["pidstat", "-h", "-p", "ALL", "-u", "5", str(n)], "pidstat-cpu.txt"), (["pidstat", "-h", "-p", "ALL", "-r", "5", str(n)], "pidstat-mem.txt"),
            (["pidstat", "-h", "-p", "ALL", "-d", "5", str(n)], "pidstat-io.txt"), (["iostat", "-dxm", "5", str(n)], "iostat.txt"),
            (["nvidia-smi", "dmon", "-s", "pucm", "-d", "5", "-c", str(n)], "dmon.txt"), (["vmstat", "-w", "5", str(n)], "vmstat.txt")]
    for c, f in sysc:
        th.append(threading.Thread(target=tofile, args=(c, os.path.join(outdir, f), S + 60)))
    for x in th:
        x.start()
    for k in (1, 2, 3):                       # idle threads too, which the 'record' leaves out
        time.sleep(S / 4)
        with open(os.path.join(outdir, f"dump-{k}.txt"), "w") as f:
            for t in T:
                f.write(f"=== {t['container']} {t['script']} pid {t['pid']}\n")
                f.write(run([SPY if a.spy is None else a.spy, "dump", "--nonblocking", "-p", str(t["pid"])], 30) + "\n")
    for x in th:
        x.join()
    with open(os.path.join(outdir, "context.txt"), "w") as f:
        f.write(run(["docker", "stats", "--no-stream"], 30))
        for p in ("cpu", "io", "memory"):
            f.write(f"--- pressure {p}\n" + (open(f"/proc/pressure/{p}").read() if os.path.exists(f"/proc/pressure/{p}") else ""))
        f.write("--- status.json\n" + json.dumps(load(os.path.join(a.loop_dir, "status.json"))) + "\n")
        f.write(run(["uptime"]) + run(["free", "-m"]))
    log(f"round {outdir}: done", fh)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--new-regex", default=None, help="regex of the hop id to watch; default $PROFILE_NEW_REGEX, else the hop status.json names (no release id is written here)")
    p.add_argument("--loop-dir", default=LOOP)
    p.add_argument("--out", default=OUT)
    p.add_argument("--spy", default=None)
    p.add_argument("--every", type=int, default=1200)
    p.add_argument("--sample", type=int, default=60)
    p.add_argument("--rate", type=int, default=50)
    p.add_argument("--max-hours", type=float, default=10)
    p.add_argument("--wait-max-hours", type=float, default=36)
    p.add_argument("--container-filter", default=r"^search-build($|-gpu)")
    p.add_argument("--extra-match", default=r"pipeline_loop\.py|finished_build\.py|replay_driver\.py|replay_engine\.py")
    p.add_argument("--from", dest="frm", choices=("rebuild", "replay"), default="rebuild", help="replay: start once the sweep is done, so the replay is sampled too")
    p.add_argument("--probe", action="store_true")
    p.add_argument("--now", action="store_true")
    a = p.parse_args()
    if a.probe:
        s, h = state(a.loop_dir, hop_regex(a), a.frm); print(s, h or ""); return 0
    os.makedirs(a.out, exist_ok=True)
    if a.now:
        d = os.path.join(a.out, "_manual", datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
        round_(d, a, None); print(d); return 0
    t_wait = time.time(); hop = None; start = None; k = 0; fh = None
    while True:
        rx = hop_regex(a)
        s, h = state(a.loop_dir, rx, a.frm)
        if s == "ACTIVE" and start is None:
            hop, start = h, time.time()
            os.makedirs(os.path.join(a.out, hop), exist_ok=True)
            fh = open(os.path.join(a.out, hop, "watcher.log"), "a")
            log(f"hop {hop} is in its {a.frm}: sampling every {a.every} s for up to {a.max_hours} h", fh)
        if start is not None:
            if s in ("DONE", "FAILED") and h == hop:
                log(f"FINISHED: hop {hop} is {s} after {k} rounds", fh); return 0
            if time.time() - start > a.max_hours * 3600:
                log(f"FINISHED: {a.max_hours} h limit reached after {k} rounds; hop state {s}", fh); return 0
            if time.time() >= start + k * a.every:
                k += 1
                round_(os.path.join(a.out, hop, datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")), a, fh)
                continue
        elif time.time() - t_wait > a.wait_max_hours * 3600:
            print(f"{now()} FINISHED: no hop ({rx or 'none open'}) reached its rebuild in {a.wait_max_hours} h", flush=True); return 0
        elif int(time.time()) % 3600 < 30:
            print(f"{now()} waiting: {s} {h or ''}", flush=True)
        time.sleep(30)


if __name__ == "__main__":
    sys.exit(main())
