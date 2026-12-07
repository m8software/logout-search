#!/usr/bin/env python3
"""typing-list-compare.py: the judged comparison for epic phase 3, design 2.1 option 1 (owner decision 2026-11-26).

Question: if the typing list (k=8) is derived as the first 8 rows of the submitted list (k=20) instead of being computed on its
own, is it worse? Arm `typing-today` = the stored typing answer (key NAME); arm `typing-prefix` = the first 8 rows of the stored
submitted answer (key NAME\\x1ffull), both read from the builder store for one release. No engine runs.

    typing-list-compare.py extract-base STORE RELEASE OUTDIR [N=400] [SEED=691]   base-stage rows (the stage option 1 changes); N names with both parts stored
    typing-list-compare.py extract STORE RELEASE OUTDIR [N=400] [SEED=691]   -> finished answers' lists (a noisier proxy: 172 of 217 base-equal names still differ)
    typing-list-compare.py differing OUTDIR JUDGEDIR                         the names whose 8 urls differ, as the two arms' lists in JUDGEDIR
                                                                             (identical lists tie by construction and are not sent to the judge)
    typing-list-compare.py analyze OUTDIR EXPORT.jsonl                       per-name wins/ties/losses from `list-judge.py export` of JUDGEDIR

The lists files are list-judge.py's format, so `list-judge.py judge OUTDIR typing-today typing-prefix` judges them (Clef 27B, free
tier). The store is opened read-only. Judge verdict: a row is relevant at P >= 0.5 (list-judge's rule); a name is won by the prefix arm
when it shows more relevant rows among its 8, lost when fewer, tied when equal (identical lists tie by construction).
"""
import json
import random
import sqlite3
import sys
import zlib
from pathlib import Path

TOP = 8
FULL = "\x1ffull"


def rows_of(body):
    d = json.loads(zlib.decompress(body))
    return [{"url": x.get("url", ""), "title": x.get("title", ""), "source": x.get("source", ""),
             **{f: x[f] for f in ("score", "ce") if x.get(f) is not None}} for x in (d.get("results") or []) if x.get("url")]


def _q1(c, sql, args):
    """One row; the live store is in WAL mode, a read-only open can answer 'attempt to write a readonly database' for a moment."""
    import time
    for _ in range(60):
        try:
            return c.execute(sql, args).fetchone()
        except sqlite3.OperationalError:
            time.sleep(0.5)
    raise SystemExit("store busy: " + sql)


def base_rows(c, answer):
    """Rows of the answer's stored base part (the ranked list BEFORE the later stages), or None when the part is not in the store.
    Option 1 changes only this stage's k; card, place, list and local run on its output for each form."""
    ks = (answer.get("pk") or {}).get("base") or []
    if len(ks) != 1:
        return None
    r = _q1(c, "select body from parts where stage='base' and key=?", (ks[0],))
    if not r:
        return None
    body = json.loads(zlib.decompress(r[0]))
    v = body.get("v") if isinstance(body, dict) else None
    return [{"url": x.get("url", ""), "title": x.get("title", ""), "source": x.get("source", ""),
             **{f: x[f] for f in ("score", "ce") if x.get(f) is not None}} for x in (v or []) if x.get("url")]


def extract_base(store, release, outdir, n=400, seed=691):
    """Arms at the base stage: typing-today = the typing answer's base part (k=8); typing-prefix = the first 8 rows of the submitted
    answer's base part (k=20). The first n names (seed order) whose both base parts are still in the store."""
    c = sqlite3.connect(f"file:{store}?mode=ro", uri=True, timeout=60)
    keys = {k for (k,) in c.execute("select key from finished where release=?", (release,))}
    names = sorted(k for k in keys if not k.endswith(FULL) and k + FULL in keys)
    random.Random(seed).shuffle(names)
    out = Path(outdir); out.mkdir(parents=True, exist_ok=True)
    got = tried = same = 0
    with open(out / "typing-today.lists.jsonl", "w", encoding="utf-8") as fa, open(out / "typing-prefix.lists.jsonl", "w", encoding="utf-8") as fb:
        for q in names:
            if got >= n:
                break
            tried += 1
            a = base_rows(c, json.loads(zlib.decompress(_q1(c, "select body from finished where release=? and key=?", (release, q))[0])))
            b = base_rows(c, json.loads(zlib.decompress(_q1(c, "select body from finished where release=? and key=?", (release, q + FULL))[0])))
            if not a or not b:
                continue
            a, b = a[:TOP], b[:TOP]
            got += 1
            same += [r["url"] for r in a] == [r["url"] for r in b]
            for f, rows in ((fa, a), (fb, b)):
                f.write(json.dumps({"q": q, "kind": "typing", "rows": rows}, ensure_ascii=False) + "\n")
    print(f"{release}: {len(names)} names with both forms; drew {tried} (seed {seed}), {got} have both base parts in the store; "
          f"{same} have the same 8 urls in the same order, {got - same} differ", file=sys.stderr)


def extract(store, release, outdir, n=400, seed=691):
    c = sqlite3.connect(f"file:{store}?mode=ro", uri=True, timeout=60)
    keys = {k for (k,) in c.execute("select key from finished where release=?", (release,))}
    names = sorted(k for k in keys if not k.endswith(FULL) and k + FULL in keys)
    random.Random(seed).shuffle(names)
    out = Path(outdir); out.mkdir(parents=True, exist_ok=True)
    same = 0
    with open(out / "typing-today.lists.jsonl", "w", encoding="utf-8") as fa, open(out / "typing-prefix.lists.jsonl", "w", encoding="utf-8") as fb:
        for q in names[:n]:
            a = rows_of(c.execute("select body from finished where release=? and key=?", (release, q)).fetchone()[0])[:TOP]
            b = rows_of(c.execute("select body from finished where release=? and key=?", (release, q + FULL)).fetchone()[0])[:TOP]
            same += [r["url"] for r in a] == [r["url"] for r in b]
            for f, rows in ((fa, a), (fb, b)):
                f.write(json.dumps({"q": q, "kind": "typing", "rows": rows}, ensure_ascii=False) + "\n")
    print(f"{release}: {len(keys)} keys, {len(names)} names with both forms, {min(n, len(names))} sampled (seed {seed}); "
          f"{same} have the same 8 urls in the same order", file=sys.stderr)


def differing(outdir, judgedir):
    out = Path(judgedir); out.mkdir(parents=True, exist_ok=True)
    A = [json.loads(x) for x in open(Path(outdir) / "typing-today.lists.jsonl", encoding="utf-8")]
    B = [json.loads(x) for x in open(Path(outdir) / "typing-prefix.lists.jsonl", encoding="utf-8")]
    k = 0; rows = set()
    with open(out / "typing-today.lists.jsonl", "w", encoding="utf-8") as fa, open(out / "typing-prefix.lists.jsonl", "w", encoding="utf-8") as fb:
        for a, b in zip(A, B):
            if [r["url"] for r in a["rows"]] == [r["url"] for r in b["rows"]]:
                continue
            k += 1
            for f, o in ((fa, a), (fb, b)):
                f.write(json.dumps(o, ensure_ascii=False) + "\n")
                rows.update((o["q"], r["url"], r["title"], r["source"]) for r in o["rows"])
    print(f"{k} of {len(A)} names differ; {len(rows)} distinct (query, row) pairs to judge", file=sys.stderr)


def analyze(outdir, export):
    verdict = {}
    for line in open(export, encoding="utf-8"):
        o = json.loads(line)
        verdict[(o["arm"], o["q"], o["url"], o["title"], o["source"])] = o["p"]
    res, unjudged = [], 0
    A = [json.loads(x) for x in open(Path(outdir) / "typing-today.lists.jsonl", encoding="utf-8")]
    B = [json.loads(x) for x in open(Path(outdir) / "typing-prefix.lists.jsonl", encoding="utf-8")]

    def rel(arm, o):
        nonlocal unjudged
        got = []
        for r in o["rows"]:
            p = verdict.get((arm, o["q"], r["url"], r["title"], r["source"]))
            if p is None:
                unjudged += 1
            got.append(1 if (p or 0) >= 0.5 else 0)
        return got
    for a, b in zip(A, B):
        if [r["url"] for r in a["rows"]] == [r["url"] for r in b["rows"]]:
            res.append((a["q"], 0, 0, True, len(a["rows"]), len(b["rows"]))); continue      # identical: a tie, not judged
        ra, rb = rel("typing-today", a), rel("typing-prefix", b)
        res.append((a["q"], sum(ra), sum(rb), [r["url"] for r in a["rows"]] == [r["url"] for r in b["rows"]], len(a["rows"]), len(b["rows"])))
    n = len(res)
    win = [r for r in res if r[2] > r[1]]; loss = [r for r in res if r[2] < r[1]]; tie = n - len(win) - len(loss)
    diff = [r for r in res if not r[3]]
    print(f"names {n}; identical lists {n - len(diff)}; differing lists {len(diff)}; unjudged rows {unjudged}")
    print(f"prefix arm vs today: wins {len(win)}, ties {tie}, losses {len(loss)}  (all names)")
    d2 = [r for r in diff]
    print(f"  among the {len(d2)} differing names: wins {sum(r[2] > r[1] for r in d2)}, ties {sum(r[2] == r[1] for r in d2)}, losses {sum(r[2] < r[1] for r in d2)}")
    m = max(1, len(diff))
    print(f"over the differing names only: mean relevant rows / name: today {sum(r[1] for r in diff) / m:.3f}, prefix {sum(r[2] for r in diff) / m:.3f}")
    ra = sum(r[1] for r in diff) / max(1, sum(r[4] for r in diff)); rb = sum(r[2] for r in diff) / max(1, sum(r[5] for r in diff))
    print(f"precision (relevant/shown): today {100 * ra:.1f}%, prefix {100 * rb:.1f}%; mean rows shown {sum(r[4] for r in diff) / m:.2f} vs {sum(r[5] for r in diff) / m:.2f}")
    if d2:
        dm = [r[2] - r[1] for r in d2]; m = sum(dm) / len(dm)
        rng = __import__("random").Random(1); bs = sorted(sum(rng.choice(dm) for _ in dm) / len(dm) for _ in range(5000))
        print(f"differing names, mean change in relevant rows (prefix - today): {m:+.3f}, 95% bootstrap [{bs[125]:+.3f}, {bs[4874]:+.3f}]")
    print("names that got worse (name, relevant today -> prefix):")
    for r in sorted(loss, key=lambda r: r[2] - r[1]):
        print(f"  {r[0]!r}: {r[1]} -> {r[2]}")


if __name__ == "__main__":
    if len(sys.argv) >= 5 and sys.argv[1] == "extract-base":
        extract_base(sys.argv[2], sys.argv[3], sys.argv[4], *(int(x) for x in sys.argv[5:7]))
    elif len(sys.argv) >= 5 and sys.argv[1] == "extract":
        extract(sys.argv[2], sys.argv[3], sys.argv[4], *(int(x) for x in sys.argv[5:7]))
    elif len(sys.argv) == 4 and sys.argv[1] == "differing":
        differing(sys.argv[2], sys.argv[3])
    elif len(sys.argv) == 4 and sys.argv[1] == "analyze":
        analyze(sys.argv[2], sys.argv[3])
    else:
        sys.exit(__doc__)
