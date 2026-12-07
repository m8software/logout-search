#!/usr/bin/env bash
################################################################################
# test-search-bundle-files.sh: the engine's files are ONE list, serve/api/engine-files.txt, and it is complete.
# Before it, four hand-kept lists (both Dockerfiles, tools/dev-engine.sh, installer/bundle/build.py) drifted: shop_stores.json
# was missing from the bundle in v0.4.22 and v0.4.23 (the buy section's store pins went silently off), tv_open.py from an
# image, and Dockerfile.rtc lacked eight files. This test fails when
#   - a consumer carries its own list again (a listed name written into a Dockerfile, dev-engine.sh or build.py);
#   - a module the entry points import (search_api.py, rtc_peer.py, native_host.py; statically, including imports inside
#     functions and __import__("x") / import_module("x") with a literal) is not on the list;
#   - a data file a listed module names as a string literal and that sits beside it is not on the list;
#   - a listed name does not exist.
################################################################################
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
REPO="$REPO" python3 - <<'PY'
import ast, os, re, subprocess, sys
R = os.environ["REPO"]
API = os.path.join(R, "apps/search/serve/api")
def read(p): return open(os.path.join(R, p), encoding="utf-8").read()
fails = 0; total = 0
def check(name, ok, detail=""):
    global fails, total
    total += 1
    print(("  PASS " if ok else "  FAIL ") + name + ("" if ok else f"  [{detail}]"))
    fails += 0 if ok else 1

lines = [l.split() for l in read("apps/search/serve/api/engine-files.txt").splitlines() if l.strip() and not l.lstrip().startswith("#")]
names = [w[0] for w in lines]
files = [n for n in names if not n.endswith("/")]
check("the list has entries and no name twice", len(names) > 40 and len(set(names)) == len(names), sorted({n for n in names if names.count(n) > 1}))
check("every listed name exists beside the engine", all(os.path.exists(os.path.join(API, n)) for n in names), [n for n in names if not os.path.exists(os.path.join(API, n))])

# the shell reader gives the same names as this parser (the Dockerfiles and dev-engine.sh use it)
sh = subprocess.run(["bash", os.path.join(API, "engine-files.sh"), "list"], capture_output=True, text=True).stdout.split()
check("engine-files.sh list gives the list's names", sh == names, sorted(set(sh) ^ set(names)))

# the bundle reads the list: its names equal the list less the build-only lines
b = read("apps/search/installer/bundle/build.py")
check("build.py reads engine-files.txt", "engine-files.txt" in b)
sys.path.insert(0, os.path.join(R, "apps/search/installer/bundle"))
try:
    import build as bb
    run = [w[0] for w in lines if w[1:2] != ["build"]]
    got = bb.ENGINE_FILES + [d + "/" for d in bb.ENGINE_DIRS]
    check("the bundle ships exactly the runtime names", sorted(got) == sorted(run), sorted(set(got) ^ set(run)))
except Exception as e:
    check("build.py imports", False, repr(e))

# no consumer carries its own list again
own = {"Dockerfile": "apps/search/serve/api/Dockerfile", "Dockerfile.rtc": "apps/search/serve/api/Dockerfile.rtc",
       "dev-engine.sh": "apps/search/tools/dev-engine.sh", "build.py": "apps/search/installer/bundle/build.py"}
allowed = {"av_absent.py", "rtc_selfcheck.py", "search_api.py", "rtc_peer.py", "native_host.py", "ice_addresses.py", "ranker.json", "NOTICE"}   # named on purpose: the entry points, the `av` stand-in, the build check, a comment
for label, p in own.items():
    t = read(p)
    lit = sorted(n for n in files if n not in allowed and re.search(r'(?<![\w./-])' + re.escape(n) + r'(?![\w])', t))
    check(f"{label} carries no list of its own", not lit, lit)
for label in ("Dockerfile", "Dockerfile.rtc"):
    check(f"{label} builds from engine-files.txt", "engine-files.txt" in read(own[label]) and "--from=files" in read(own[label]))
check("dev-engine.sh reads engine-files.sh", "engine-files.sh" in read(own["dev-engine.sh"]))

# imports reachable from the entry points
local = {f[:-3] for f in os.listdir(API) if f.endswith(".py")}
def refs(mod):
    t = ast.parse(open(os.path.join(API, mod + ".py"), encoding="utf-8").read()); out = set()
    for n in ast.walk(t):
        if isinstance(n, ast.Import): out |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.module and n.level == 0: out.add(n.module.split(".")[0])
        elif isinstance(n, ast.Call) and n.args and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str):
            f = n.func; fn = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
            if fn in ("__import__", "import_module"): out.add(n.args[0].value.split(".")[0])
    return out & local
seen = set(); todo = ["search_api", "rtc_peer", "native_host"]
while todo:
    m = todo.pop()
    if m in seen: continue
    seen.add(m); todo += sorted(refs(m))
check("the entry points are found", {"search_api", "rtc_peer", "native_host"} <= local)
missing = sorted(m + ".py" for m in seen if m + ".py" not in files)
check(f"every module the engine imports is on the list ({len(seen)} reached)", not missing, missing)

# data files a listed module names as a string literal, beside the code
data = {f for f in os.listdir(API) if re.search(r"\.(json|json\.gz|tsv|tsv\.gz|csv|txt|sql|bin|db)$", f) and f != "requirements.txt" and f != "engine-files.txt"}
need = {}
for m in sorted(seen | {n[:-3] for n in files if n.endswith(".py")}):
    t = ast.parse(open(os.path.join(API, m + ".py"), encoding="utf-8").read())
    for n in ast.walk(t):
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value in data:
            need.setdefault(n.value, m)
miss = sorted(f"{f} (named in {m}.py)" for f, m in need.items() if f not in files)
check("every data file a listed module opens beside itself is on the list", not miss, miss)
print(f"\nTotal: {total}  FAIL: {fails}")
sys.exit(1 if fails else 0)
PY
