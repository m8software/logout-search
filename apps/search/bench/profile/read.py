#!/usr/bin/env python3
"""Reads what watch.py recorded: python3 read.py <out>/<hop> [--top N]
Per process role (container + script): samples per round / (rate x seconds) = how busy its Python was, top self and inclusive functions, what idle threads wait on
(from the dumps). Then CPU / RSS / disk per builder process (pidstat), disks (iostat), GPU (dmon), by round."""
import argparse, collections, glob, os, re, sys

p = argparse.ArgumentParser(); p.add_argument("hop_dir"); p.add_argument("--top", type=int, default=12)
p.add_argument("--rate", type=int, default=50); p.add_argument("--sample", type=int, default=60)
a = p.parse_args()
rounds = sorted(d for d in glob.glob(os.path.join(a.hop_dir, "2*")) if os.path.isdir(d))
if not rounds:
    sys.exit(f"no rounds under {a.hop_dir}")
cap = a.rate * a.sample


def tbl(rows, head):
    w = [max(len(str(r[i])) for r in rows + [head]) for i in range(len(head))]
    for r in [head] + rows:
        print("  " + "  ".join(str(c).ljust(w[i]) if i == 0 else str(c).rjust(w[i]) for i, c in enumerate(r)))


def num(x):
    try:
        return float(x)
    except ValueError:
        return 0.0


def table_rows(path):   # sysstat/dmon style: '# header' line then rows (header repeats)
    cols = None; out = []
    try:
        for ln in open(path, errors="replace"):
            s = ln.split()
            if not s:
                continue
            if s[0] == "r" and "swpd" in s:
                cols = s; continue
            if s[0] == "#" or s[0] == "Device":
                if s[0] == "#" and len(s) > 2 and s[1] == "Idx":
                    continue                              # dmon unit line
                cols = s[1:] if s[0] == "#" else s
                continue
            if cols and len(s) >= len(cols):
                out.append(dict(zip(cols, s[:len(cols) - 1] + [" ".join(s[len(cols) - 1:])])))
    except OSError:
        pass
    return out


role_samples = collections.defaultdict(lambda: collections.defaultdict(int))   # role -> round -> samples
selfc = collections.defaultdict(collections.Counter); incl = collections.defaultdict(collections.Counter); total = collections.Counter()
pid_role = {}; idle_wait = collections.defaultdict(collections.Counter)
for r in rounds:
    tg = {}
    for ln in open(os.path.join(r, "targets.tsv")) if os.path.exists(os.path.join(r, "targets.tsv")) else []:
        pid, cont, script = ln.rstrip("\n").split("\t")[:3]
        tg[pid] = f"{cont}:{script}"; pid_role[(os.path.basename(r), pid)] = f"{cont}:{script}"
    for f in glob.glob(os.path.join(r, "spy-*.raw")):
        pid = f.rsplit("__", 1)[-1][:-4]; role = tg.get(pid, "?")
        for ln in open(f, errors="replace"):
            st, _, n = ln.rstrip("\n").rpartition(" ")
            if not st or not n.isdigit():
                continue
            n = int(n); fr = st.split(";")
            role_samples[role][os.path.basename(r)] += n; total[role] += n
            selfc[role][fr[-1]] += n
            for x in set(fr):
                incl[role][x] += n
    for f in sorted(glob.glob(os.path.join(r, "dump-*.txt"))):       # the first frame under each thread header: where idle threads sit
        role = None; cur = None; want = False
        for ln in open(f, errors="replace"):
            m = re.match(r"=== (\S+) (\S+) pid", ln)
            if m:
                role = f"{m.group(1)}:{m.group(2)}"; continue
            if ln.startswith("Thread "):
                want = "(idle)" in ln or "(active)" in ln; idle = "(idle)" in ln; want = idle; continue
            if want and ln.startswith("    ") and role:
                idle_wait[role][ln.strip()] += 1; want = False

print(f"hop dir {a.hop_dir}: {len(rounds)} rounds, {os.path.basename(rounds[0])} .. {os.path.basename(rounds[-1])}")
print("\n== Python time by process role (samples; busy = samples / (rate x seconds x rounds seen). py-spy may count a thread blocked in select/read as active: the CPU truth is the pidstat table below)")
rows = []
for role, n in sorted(total.items(), key=lambda kv: -kv[1]):
    k = len(role_samples[role]); rows.append([role, k, n, f"{100.0 * n / (cap * max(k, 1)):.0f}%"])
tbl(rows, ["role", "rounds", "samples", "busy"])
for role, n in sorted(total.items(), key=lambda kv: -kv[1]):
    print(f"\n-- {role}: top self (leaf) functions")
    tbl([[f"{100.0 * c / n:5.1f}%", f] for f, c in selfc[role].most_common(a.top)], ["share", "function (file:line)"])
    print(f"-- {role}: top inclusive (on the stack)")
    tbl([[f"{100.0 * c / n:5.1f}%", f] for f, c in incl[role].most_common(a.top)], ["share", "function (file:line)"])
    if idle_wait.get(role):
        print(f"-- {role}: where idle threads wait (count over dumps)")
        tbl([[c, f] for f, c in idle_wait[role].most_common(6)], ["n", "frame"])

print("\n== Processes by CPU, RSS and disk (pidstat, mean over each round; python processes of the targets only)")
agg = collections.defaultdict(lambda: collections.defaultdict(list))
for r in rounds:
    rd = os.path.basename(r)
    for fn, keys in (("pidstat-cpu.txt", ["%CPU"]), ("pidstat-mem.txt", ["RSS"]), ("pidstat-io.txt", ["kB_rd/s", "kB_wr/s"])):
        per = collections.defaultdict(lambda: collections.defaultdict(list))
        for row in table_rows(os.path.join(r, fn)):
            role = pid_role.get((rd, row.get("PID")))
            if role:
                for k in keys:
                    per[row["PID"]][k].append(num(row.get(k, 0)))
        for pid, d in per.items():
            for k, v in d.items():
                agg[pid_role[(rd, pid)]][k].append(sum(v) / len(v))
rows = []
for role, d in sorted(agg.items()):
    m = lambda k: (sum(d[k]) / len(d[k])) if d.get(k) else 0
    rows.append([role, f"{m('%CPU'):.0f}", f"{m('RSS') / 1024:.0f}", f"{m('kB_rd/s') / 1024:.1f}", f"{m('kB_wr/s') / 1024:.1f}"])
tbl(rows, ["role (mean per process-round)", "%CPU", "RSS MB", "read MB/s", "write MB/s"])

print("\n== Machine, per round: iostat busiest device, GPU, vmstat")
rows = []
for r in rounds:
    io = table_rows(os.path.join(r, "iostat.txt")); dev = collections.defaultdict(list)
    for x in io:
        dev[x["Device"]].append((num(x.get("%util")), num(x.get("rMB/s")), num(x.get("wMB/s")), num(x.get("r_await")), num(x.get("w_await"))))
    best = max(dev.items(), key=lambda kv: sum(t[0] for t in kv[1]), default=(None, []))
    nm, v = best; k = max(len(v), 1)
    g = table_rows(os.path.join(r, "dmon.txt")); gk = max(len(g), 1)
    vm = table_rows(os.path.join(r, "vmstat.txt"))[1:]; vk = max(len(vm), 1)
    rows.append([os.path.basename(r), nm or "-", f"{sum(t[0] for t in v) / k:.0f}%", f"{sum(t[1] for t in v) / k:.1f}", f"{sum(t[2] for t in v) / k:.1f}",
                 f"{sum(t[3] for t in v) / k:.1f}/{sum(t[4] for t in v) / k:.1f}",
                 f"{sum(num(x.get('sm')) for x in g) / gk:.0f}%", f"{sum(num(x.get('mem')) for x in g) / gk:.0f}%", f"{max([num(x.get('fb')) for x in g] or [0]):.0f}",
                 f"{sum(num(x.get('wa')) for x in vm) / vk:.0f}%", f"{sum(num(x.get('id')) for x in vm) / vk:.0f}%"])
tbl(rows, ["round", "busiest dev", "util", "rMB/s", "wMB/s", "r/w await ms", "GPU sm", "GPU mem", "GPU MB", "cpu wa", "cpu idle"])
