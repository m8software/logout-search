#!/usr/bin/env python3
"""Automatic updates for an installed logout search: the program and the search data (owner 2026-11-14: "yes build
the auto updates").

The running engine's `start` process checks once a day, between 03:00 and 05:00 local time (or at the next start when
the computer was off then, after 36 hours), and on request (`logout-search autoupdate now`, the tray's "Check for updates
now"):

  program   GitHub's latest release of m8software/logout-search. A newer version than this program's: the file for this
            system is downloaded and its SHA-256 compared with the release's SHA256SUMS before anything runs it.
              Linux, macOS  the new program folder is unpacked beside BASE/app, its `version` must answer with the new
                            version, then the two folders are swapped and the engine restarts (exit 75: systemd and
                            launchd start it again; the Windows tray does too).
              Windows       the new logout-search-setup.exe runs with --update: it closes this program and the tray,
                            unpacks the new folder over BASE/app and starts the tray again (a running program's files
                            cannot be replaced from inside it on Windows).
            Only a program built from a release tag updates itself (version.txt, written by bundle/build.py); a build
            from a branch or this checkout never does.
  data      the signed monthly update of the search data (release/update_fetch.py and update_apply.py, the existing
            `logout-search update`): every file checked against the pinned key, the new release switched in by one
            rename, the old one kept for `update_apply.py rollback`. Run at low priority; the engine restarts only when
            an update was applied.

The state is DATA/state/autoupdate.json: {"enabled", "last_check", "last_result", "requested", "program", "data", "channel",
"verify", "failed", "selftest", "rollback"}. `enabled: false` stops both. Nothing is sent but the two downloads' ordinary
requests (GitHub, Hugging Face).

Channels. "stable" (the default) follows GitHub's latest release, the data release's latest.json and the answers'
manifest.json. "beta" follows the newest release GitHub has, pre-releases included, latest-beta.json and manifest-beta.json,
each falling back to the stable one while there is no beta. Our own boxes run beta; a release is promoted to stable (the
pre-release flag off, `hf_dataset.py promote`, `lists_build.py promote`) when they have run it healthy for a day.

Self-test. An update that needs the engine to restart (program, data release, add-ons, a re-based answers file) leaves
`verify` in the state file; the program that starts afterwards (`logout-search start`) runs selftest.py against its own engine
and, when it fails, goes back: the previous program folder (BASE/app.old, kept until the test passes; on Windows the setup
program's --rollback), the previous data release (`update_apply.py rollback`), the add-on removed, or the answers file
switched off (the engine then answers live) until a newer version replaces it from its base. A version that failed is written
to `failed` and never fetched again: a newer one is. A new answers file that needs no restart is tested in place.

    logout-search autoupdate status|on|off|now|channel stable|beta --dest DATA

Standard library only.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request

REPO = "m8software/logout-search"
API_LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
UA = "logout-search-updater"
EXIT_RESTART = 75                       # EX_TEMPFAIL: systemd's Restart=on-failure, launchd's KeepAlive and the tray restart it
EXIT_REFUSED = 2                        # logout_search's exit for install.InstallError (`REFUSED: ...` on stderr)
DAY = 86400
CHECK_HOURS = (3, 5)                    # the window a daily check prefers, local time (at_hour in the state moves it)
OVERDUE_S = 36 * 3600                   # a computer that was off in the window checks at the next start after this
FIRST_DELAY_S = 600                     # never in the first minutes after a start: the index is loading
API_RELEASES = f"https://api.github.com/repos/{REPO}/releases?per_page=100"
CHANNELS = ("stable", "beta")
INBOX_CEILING_S = 6 * 3600               # the longest ONE look waits for the engine to take in an answers part (then: "not yet", never off)
INBOX_STALL_S = 1800                     # ... or the engine making no progress (the store file not growing) for this long: "not yet"
PENDING_RECHECK_S = 900                  # a take-in that is "not yet" is looked at again this often
NETWORK_RETRY_S = 15 * 60                # retry sooner when every part of a check failed on the network
NETWORK_RETRY_MAX = 4                    # up to 4 short retries (1 h), then wait for the next night window
OLD_TIMEOUT_WHY = "the engine had not taken in the answers parts after"     # v0.4.24-v0.4.25 switched the answers off for this (buildbox, 2026-11-16)
ASSETS = {"win32": "logout-search-setup.exe", "linux": "logout-search-linux-x86_64.tar.gz",
          "darwin": "logout-search-macos-arm64.tar.gz"}


# ================================================================================================ state
def state_path(data: str) -> str:
    return os.path.join(data, "state", "autoupdate.json")


def load(data: str) -> dict:
    try:
        with open(state_path(data), encoding="utf-8") as f:
            s = json.load(f)
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def save(data: str, s: dict) -> None:
    p = state_path(data)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(s, f, indent=1, sort_keys=True)
    os.replace(p + ".tmp", p)


def enabled(s: dict) -> bool:
    return s.get("enabled", True) is not False


def due(s: dict, now: float, started: float) -> bool:
    """Whether to check now: asked for, or a day since the last check in the night window, or overdue."""
    if not enabled(s):
        return False
    if s.get("requested"):
        return True
    pend = s.get("lists_pending")
    if isinstance(pend, dict) and now - started >= 120 and now - float(pend.get("checked") or 0) >= PENDING_RECHECK_S:
        return True                                        # an answers part that was "not yet": look again
    if now - started < FIRST_DELAY_S:
        return False
    if s.get("followup"):
        return True                                        # a program update in the night window: the rest of the night's check now
    nr = s.get("network_retry")
    if isinstance(nr, dict) and now >= float(nr.get("at") or 0):
        return True                                        # every part failed on a network error: try again soon
    last = float(s.get("last_check") or 0)
    if now - last >= OVERDUE_S:
        return True
    return now - last >= DAY - 3600 and in_window(s, now)


def at_hour(s: dict) -> int:
    """The hour a daily check's two-hour window starts (the tray's "Check between"); 3 = 03:00-05:00."""
    v = s.get("at_hour", CHECK_HOURS[0])
    return v if isinstance(v, int) and 0 <= v <= 23 else CHECK_HOURS[0]


def in_window(s: dict, now: float) -> bool:
    return (time.localtime(now).tm_hour - at_hour(s)) % 24 < CHECK_HOURS[1] - CHECK_HOURS[0]


# ================================================================================================ versions
def parse_version(v: str):
    """(0, 4, 2) from "v0.4.2" / "0.4.2"; None for anything that is not a release version ("dev", "0.1-dev")."""
    m = re.fullmatch(r"v?(\d+)\.(\d+)(?:\.(\d+))?", (v or "").strip())
    return tuple(int(x or 0) for x in m.groups()) if m else None


def newer(latest: str, mine: str) -> bool:
    a, b = parse_version(latest), parse_version(mine)
    return a is not None and b is not None and a > b


# ================================================================================================ downloads
def get(url: str, timeout: float = 60):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/octet-stream, application/json"}),
                                  timeout=timeout)


def channel_of(s: dict) -> str:
    v = s.get("channel")
    return v if v in CHANNELS else "stable"


def pick_beta(releases: list) -> dict | None:
    """The newest release by version among GitHub's, pre-releases included, drafts never."""
    best = None
    for r in releases:
        v = parse_version(r.get("tag_name") or "")
        if r.get("draft") or v is None:
            continue
        if best is None or v > parse_version(best["tag_name"]):
            best = r
    return best


def latest_release(fetch=None, channel: str = "stable") -> dict:
    """{"version", "assets": {name: url}} of the latest GitHub release (stable) or the newest one, pre-release or not (beta)."""
    if fetch is not None:
        return fetch()
    if channel == "beta":
        with get(API_RELEASES, 30) as r:
            d = pick_beta(json.load(r)) or {}
    else:
        with get(API_LATEST, 30) as r:
            d = json.load(r)
    return {"version": d.get("tag_name") or "", "assets": {a["name"]: a["browser_download_url"] for a in d.get("assets") or []},
            "prerelease": bool(d.get("prerelease"))}


# ================================================================================================ failed versions, the previous kept
def failed_list(s: dict, kind: str) -> list:
    v = (s.get("failed") or {}).get(kind)
    return [str(x) for x in v] if isinstance(v, list) else []


def mark_failed(s: dict, kind: str, ident: str, on_data: str | None = None) -> None:
    """on_data (a program): the data release it failed on. A program is kept away only while that release is installed."""
    f = s.setdefault("failed", {})
    f[kind] = sorted(set(failed_list(s, kind)) | {str(ident)})[-20:]
    if kind == "program" and on_data:
        on = s.setdefault("failed_on_data", {})
        on[str(ident)] = "" if str(ident) in on else str(on_data)      # a second failure: for good (one more try, not one a day)
        for k in [k for k in on if k not in f[kind]]:
            del on[k]


def program_skip(s: dict, release) -> list:
    """The program versions not to try now: those that failed their self-test here, except one that failed on ANOTHER data
    release than the one installed now. On Windows a program can fail only because its data was not here yet (it cannot be asked
    beforehand: the setup program swaps it; revert records the release on win32 only); once the data has moved it gets ONE more try (a second failure is for good). A version with no record of the
    release it failed on stays away for good, as before."""
    on = s.get("failed_on_data") if isinstance(s.get("failed_on_data"), dict) else {}
    return [v for v in failed_list(s, "program") if not (release and on.get(v) and on[v] != release)]


def base_of(data: str) -> str:
    return os.path.dirname(data) if os.path.basename(data) == "data" else data


def begin_verify(s: dict, kind: str, frm, to, **extra) -> None:
    """The next start of the engine tests this update (verify() below) and goes back when it fails."""
    s["verify"] = dict({"kind": kind, "from": frm, "to": to, "at": int(time.time())}, **extra)


def parse_sums(text: str) -> dict:
    out = {}
    for ln in text.splitlines():
        parts = ln.strip().split()
        if len(parts) == 2 and re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            out[parts[1].lstrip("*")] = parts[0]
    return out


def download(url: str, dest: str, sha256: str, opener=None) -> None:
    """dest, with its SHA-256 checked; a file that does not match is removed and refused."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    h = hashlib.sha256()
    with (opener or get)(url, 600) as r, open(dest + ".part", "wb") as f:
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            h.update(b)
            f.write(b)
    if h.hexdigest() != sha256:
        os.remove(dest + ".part")
        raise RuntimeError(f"{os.path.basename(dest)}: SHA-256 {h.hexdigest()[:16]}... is not the published {sha256[:16]}...")
    os.replace(dest + ".part", dest)


# ================================================================================================ the program
def program_update(base: str, platform: str, mine: str, app_dir: str, rel: dict, opener=None, runner=subprocess.run,
                   skip=(), data: str | None = None) -> dict:
    """{"action": "none"|"restart"|"handed-over", ...}. app_dir: the folder this program runs from. skip: versions that failed
    their self-test here. The folder it replaces stays as BASE/app.old until the new program passes its self-test (verify).
    data: the data folder; given, the new program is asked BEFORE the swap whether it can start the engine on the release
    installed now (`start --print-env`, which builds the engine's settings and starts nothing). One that refuses is not put in
    place and not marked failed: {"action": "none", "waits_for_data": True}, tried again at the next check (v0.4.54, 2026-12-08:
    it loaded a reranker file the published release did not hold)."""
    shutil.rmtree(os.path.join(base, "app.bad"), ignore_errors=True)             # a rolled-back program's folder, left for this
    if parse_version(mine) is None:
        return {"action": "none", "why": f"version {mine!r} is not a release build: it does not update itself"}
    if not newer(rel["version"], mine):
        return {"action": "none", "version": mine, "latest": rel["version"]}
    if os.path.normcase(os.path.realpath(app_dir)) != os.path.normcase(os.path.realpath(os.path.join(base, "app"))):
        return {"action": "none", "why": f"this program runs from {app_dir}, not {os.path.join(base, 'app')}: not replaced"}
    if rel["version"].lstrip("v") in {str(x).lstrip("v") for x in skip}:
        return {"action": "none", "version": mine, "latest": rel["version"],
                "why": f"{rel['version']} failed its self-test here: it waits for a newer version"}
    name = ASSETS.get(platform)
    if not name or name not in rel["assets"] or "SHA256SUMS" not in rel["assets"]:
        return {"action": "none", "why": f"release {rel['version']} has no {name} for this system"}
    with (opener or get)(rel["assets"]["SHA256SUMS"], 60) as r:
        sums = parse_sums(r.read().decode("utf-8", "replace"))
    if name not in sums:
        return {"action": "none", "why": f"{name} is not in the release's SHA256SUMS"}
    dl = os.path.join(base, ".download", f"program-{rel['version']}")
    shutil.rmtree(dl, ignore_errors=True)
    path = os.path.join(dl, name)
    download(rel["assets"][name], path, sums[name], opener)
    new_version = rel["version"].lstrip("v")
    if platform == "win32":
        # the setup program closes this program and the tray, replaces BASE/app and starts the tray again
        runner_popen = getattr(runner, "popen", None) or subprocess.Popen
        runner_popen([path, "--update", "--dest", base], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, creationflags=0x00000008 | 0x00000200 | 0x08000000)
        return {"action": "handed-over", "version": new_version, "setup": path}      # the download stays: its --rollback is the way back
    app = os.path.join(base, "app")
    new = app + ".new"
    shutil.rmtree(new, ignore_errors=True)
    os.makedirs(new)
    with tarfile.open(path) as t:
        members = []
        for m in t.getmembers():
            parts = m.name.split("/", 1)
            if len(parts) < 2 or not parts[1] or m.name.startswith("/") or ".." in m.name.split("/"):
                continue
            if m.issym() or m.islnk():
                if os.path.isabs(m.linkname) or ".." in m.linkname.split("/"):
                    continue
            m.name = parts[1]                              # --strip-components=1, as install.sh does
            members.append(m)
        t.extractall(new, members=members)
    exe = os.path.join(new, "logout-search")
    r = runner([exe, "version"], capture_output=True, text=True, timeout=300)
    try:
        got = json.loads(r.stdout).get("launcher")
    except (ValueError, AttributeError):
        got = None
    if r.returncode or got != new_version:
        shutil.rmtree(new, ignore_errors=True)
        raise RuntimeError(f"the new program did not start here (exit {r.returncode}, version {got!r}): kept {mine}")
    if data:
        c = runner([exe, "start", "--dest", data, "--print-env"], capture_output=True, text=True, timeout=300)
        refused = [ln for ln in (getattr(c, "stderr", "") or "").splitlines() if "REFUSED" in ln]
        if c.returncode == EXIT_REFUSED and refused:
            shutil.rmtree(new, ignore_errors=True)
            shutil.rmtree(dl, ignore_errors=True)
            return {"action": "none", "version": mine, "latest": rel["version"], "waits_for_data": True,
                    "why": f"{rel['version']} cannot start on the data installed now: it waits for the data update ({refused[-1].strip()[:200]})"}
    old = app + ".old"
    shutil.rmtree(old, ignore_errors=True)
    os.replace(app, old)                                   # kept: the self-test's way back (verify removes it once it passes)
    os.replace(new, app)
    shutil.rmtree(dl, ignore_errors=True)
    return {"action": "restart", "version": new_version}


# ================================================================================================ the data
def pem(pubkey: str, path: str) -> str:
    """The pinned key as a PEM file (update_apply.py reads one): ed25519:<64 hex> -> SubjectPublicKeyInfo.
    Several keys (`ed25519:<hex>,ed25519:<hex>`, a rotation) -> one PEM block each, in the one file."""
    import base64
    text = ""
    for one in (k.strip() for k in pubkey.split(",") if k.strip()):
        raw = bytes.fromhex(one.split(":", 1)[1])
        der = bytes.fromhex("302a300506032b6570032100") + raw
        text += "-----BEGIN PUBLIC KEY-----\n" + base64.b64encode(der).decode() + "\n-----END PUBLIC KEY-----\n"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="ascii") as f:
        f.write(text)
    return path


def current_release(data: str):
    try:
        import release_ptr
        return release_ptr.current_id(data)
    except Exception:  # noqa: BLE001
        return None


def data_update(data: str, program: list, source: str, pubkey: str, platform: str, runner=subprocess.run,
                current=current_release, channel: str = "stable", skip=()) -> dict:
    """Applied or not is read from the `current` pointer before and after (update_apply's own lines share stdout).
    skip: release ids that failed their self-test here: when the channel's latest is one of them, nothing is fetched."""
    key = pem(pubkey, os.path.join(data, "state", "release-key.pem"))
    before = current(data)
    kw = {"creationflags": 0x00004000 | 0x08000000} if platform == "win32" else {"preexec_fn": lambda: os.nice(10)}
    chan = ["--channel", "beta"] if channel == "beta" else []
    if skip:
        c = runner(program + ["update", "--dest", data, "--source", source, "--pubkey", key, "--check"] + chan,
                   capture_output=True, text=True, timeout=600, **kw)
        planned = last_json(c.stdout)
        if planned.get("latest") in set(skip):
            return {"action": "none", "release": before, "latest": planned["latest"],
                    "why": f"release {planned['latest']} failed its self-test here: it waits for a newer one"}
    r = runner(program + ["update", "--dest", data, "--source", source, "--pubkey", key, "--metered", "auto"] + chan,
               capture_output=True, text=True, timeout=6 * 3600, **kw)
    out = {}
    text = r.stdout or ""
    at = text.rfind("\n{")                                # update_fetch's summary is the last JSON object printed
    for chunk in (text, text[at + 1:] if at >= 0 else ""):
        try:
            out = json.loads(chunk)
            break
        except ValueError:
            continue
    if r.returncode == 3:
        return {"action": "none", "why": "no update path from this data: a new full release is out (install it again to move to it)",
                "latest": out.get("latest")}
    if r.returncode:
        raise RuntimeError("data update refused: " + ((r.stderr or "").strip().splitlines() or ["(no message)"])[-1][:300])
    after = current(data)
    if (before is not None and after is not None and after != before) or out.get("applied"):
        return {"action": "restart", "release": after or out.get("latest")}
    return {"action": "none", "release": after or out.get("current") or out.get("latest")}


# ================================================================================================ the add-ons
def last_json(text: str) -> dict:
    """The last JSON object a command printed (its own progress lines may come first)."""
    text = (text or "").strip()
    for start in [0] + [i + 1 for i, ch in enumerate(text) if ch == "\n" and text[i + 1:i + 2] == "{"][::-1]:
        try:
            v = json.loads(text[start:])
            return v if isinstance(v, dict) else {}
        except ValueError:
            continue
    return {}


def addons_update(data: str, program: list, source: str, pubkey: str, platform: str, runner=subprocess.run, skip=()) -> dict:
    """The signed add-ons public and a home server run with (wikilinks, se-howto: install.ADDONS): each one that fits
    this data and is missing, older than the published one, or damaged is installed. skip: names this program cannot use (the
    translate add-on without llama.cpp's server, as in the Docker image), never downloaded. -> {"action", "installed": [...]}"""
    kw = {"creationflags": 0x00004000 | 0x08000000} if platform == "win32" else {"preexec_fn": lambda: os.nice(10)}
    r = runner(program + ["addon", "list", "--dest", data, "--source", source, "--pubkey", pubkey],
               capture_output=True, text=True, timeout=600, **kw)
    if r.returncode:
        raise RuntimeError("add-on list refused: " + ((r.stderr or "").strip().splitlines() or ["(no message)"])[-1][:300])
    got = last_json(r.stdout)
    have = {a["name"]: a for a in got.get("installed") or []}
    done = []
    for a in got.get("available") or []:
        if not a.get("fits_current") or "unavailable" in a or a.get("name") in skip:
            continue
        h = have.get(a["name"])
        if h and h.get("version") == a.get("version") and h.get("intact") and h.get("fits_current"):
            continue
        r = runner(program + ["addon", "install", a["name"], "--dest", data, "--source", source, "--pubkey", pubkey],
                   capture_output=True, text=True, timeout=6 * 3600, **kw)
        if r.returncode:
            raise RuntimeError(f"add-on {a['name']} refused: " + ((r.stderr or "").strip().splitlines() or ["(no message)"])[-1][:300])
        done.append(a["name"])
    return {"action": "restart" if done else "none", "installed": done}


def lists_update(data: str, program: list, source: str, platform: str, runner=subprocess.run, channel: str = "stable",
                skip=()) -> dict:
    """The hand-picked lists and finished answers public serves (install.py lists): the parts this install has not taken
    are dropped in the engine's store inbox, which the running engine reads by itself: never a restart."""
    kw = {"creationflags": 0x00004000 | 0x08000000} if platform == "win32" else {"preexec_fn": lambda: os.nice(10)}
    extra = (["--channel", "beta"] if channel == "beta" else []) + (["--skip", ",".join(skip)] if skip else [])
    r = runner(program + ["lists", "update", "--dest", data, "--source", source, "--metered", "auto"] + extra,
               capture_output=True, text=True, timeout=6 * 3600, **kw)
    if r.returncode:
        raise RuntimeError("lists refused: " + ((r.stderr or "").strip().splitlines() or ["(no message)"])[-1][:300])
    return last_json(r.stdout) or {"lists": "unknown"}


# ================================================================================================ the self-test, and the way back
def lists_state_file(data: str) -> str:
    return os.path.join(data, "store", "lists.json")


def set_quarantine(data: str, version) -> None:
    """Switch the answers file off for this install (install.engine_env reads it): the engine answers live until a newer
    lists version replaces it from its base (install.lists_update)."""
    p = lists_state_file(data)
    try:
        with open(p, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    if version is None:
        st.pop("quarantine", None)
    else:
        st["quarantine"] = str(version)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1, sort_keys=True)
    os.replace(p + ".tmp", p)


def quarantined(data: str):
    try:
        with open(lists_state_file(data), encoding="utf-8") as f:
            return json.load(f).get("quarantine") or None
    except (OSError, ValueError, AttributeError):
        return None


def lists_waiting(data: str) -> list:
    """The answers parts in the engine's inbox that it has not taken in yet."""
    try:
        return [n for n in os.listdir(os.path.join(data, "store", "inbox")) if n.startswith("lists-") and n.endswith(".sqlite")]
    except OSError:
        return []


def intake_running(data: str) -> bool:
    """An answers part is in the inbox: the engine is taking it in (or about to). Nothing may restart it meanwhile."""
    return bool(lists_waiting(data))


def store_sig(data: str) -> tuple:
    """Size and time of the engine's store files: they change while it takes a part in (the write-ahead file grows)."""
    out = []
    for n in ("results.sqlite", "results.sqlite-wal"):
        try:
            st = os.stat(os.path.join(data, "store", n))
            out.append((st.st_size, st.st_mtime_ns))
        except OSError:
            out.append(None)
    return tuple(out)


def wait_inbox(data: str, ceiling: float = INBOX_CEILING_S, stall: float = INBOX_STALL_S, sleep=time.sleep, clock=time.monotonic,
               progress=None) -> str:
    """"" when the engine has taken in every answers part. "the engine refused ..." when it refused one (a real failure: it renames
    the part *.bad). "pending: ..." when it is still at it after the ceiling, or shows no progress for the stall time: that is
    NOT a failure, only "not yet" (a slow disk, a virus scanner: buildbox took 10 minutes for 2.4 GB), and nothing is switched off."""
    progress = progress or (lambda: store_sig(data))
    t0 = last = clock()
    sig = progress()
    while True:
        try:
            names = os.listdir(os.path.join(data, "store", "inbox"))
        except OSError:
            return ""
        bad = [n for n in names if n.startswith("lists-") and n.endswith(".bad")]
        if bad:
            return f"the engine refused {len(bad)} answers part(s) ({bad[0]})"
        if not [n for n in names if n.startswith("lists-") and n.endswith(".sqlite")]:
            return ""
        now = clock()
        cur = progress()
        if cur != sig:
            sig, last = cur, now
        if now - t0 >= ceiling:
            return f"pending: the answers parts are still being taken in after {ceiling / 3600:.1f} h"
        if now - last >= stall:
            return f"pending: the engine has shown no progress taking in the answers parts for {int(stall / 60)} min"
        sleep(5)


def rollback_program(base: str, platform: str, v: dict, popen=None) -> dict:
    """Back to the program folder the update kept. Linux and macOS: two renames; the caller exits EXIT_RESTART. Windows: the
    running program cannot replace its own folder: the kept setup program does it (its --rollback), as --update does."""
    app = os.path.join(base, "app")
    old = app + ".old"
    if not os.path.isdir(old):
        raise RuntimeError(f"there is no previous program folder ({old}) to go back to")
    if platform == "win32":
        setup = v.get("setup")
        if not setup or not os.path.isfile(setup):
            raise RuntimeError("the setup program of the update is gone: cannot go back")
        (popen or subprocess.Popen)([setup, "--rollback", "--dest", base], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, creationflags=0x00000008 | 0x00000200 | 0x08000000)
        return {"action": "handed-over"}
    bad = app + ".bad"
    shutil.rmtree(bad, ignore_errors=True)
    os.replace(app, bad)                                   # left in place until the next update: the process running from it ends first
    os.replace(old, app)
    return {"action": "restart"}


def rollback_data(data: str, program: list, v: dict, runner=subprocess.run, current=current_release) -> dict:
    r = runner(program + ["_update-apply", "rollback", data], capture_output=True, text=True, timeout=600)
    got = current(data)
    if r.returncode or (v.get("from") and got != v["from"]):
        raise RuntimeError(f"the previous release {v.get('from')!r} could not be switched back (now {got!r}, exit {r.returncode}): "
                           + ((r.stderr or "").strip().splitlines() or ["(no message)"])[-1][:200])
    return {"action": "restart"}


def finish_verify(base: str, v: dict) -> None:
    """The test passed: what was kept for the way back is no longer needed."""
    if v.get("kind") == "program":
        shutil.rmtree(os.path.join(base, "app.old"), ignore_errors=True)
        shutil.rmtree(os.path.join(base, ".download", f"program-v{v.get('to')}"), ignore_errors=True)
        shutil.rmtree(os.path.join(base, ".download", f"program-{v.get('to')}"), ignore_errors=True)


def revert(data: str, s: dict, v: dict, why: str, *, platform: str, program: list, runner=subprocess.run, popen=None,
           current=current_release) -> str | None:
    """Go back after a failed test and record it. -> "restart" | "handed-over" | None (nothing to go back to)."""
    base, kind, to, frm = base_of(data), v.get("kind"), v.get("to"), v.get("from")
    # win32 only: elsewhere the new program was asked before the swap (program_update), so a failure there is its own
    mark_failed(s, kind, to, on_data=current(data) if kind == "program" and platform == "win32" else None)
    s["rollback"] = {"kind": kind, "from": frm, "to": to, "why": why[:400], "result": "going back", "at": int(time.time())}
    save(data, s)                                          # before anything that can end this process (the Windows hand-over closes it)
    act, how = None, ""
    try:
        if kind == "program":
            r = rollback_program(base, platform, v, popen)
            act, how = r["action"], f"program {to} -> {frm}"
        elif kind == "data":
            act, how = rollback_data(data, program, v, runner, current)["action"], f"data release {to} -> {frm}"
        elif kind == "addons":
            for n in v.get("names") or []:
                runner(program + ["addon", "remove", n, "--dest", data], capture_output=True, text=True, timeout=600)
            act, how = "restart", "add-ons " + ", ".join(v.get("names") or []) + " removed"
        elif kind == "lists":
            set_quarantine(data, to)
            act, how = "restart", f"answers file {to} switched off (the engine answers live until a newer one)"
    except Exception as e:  # noqa: BLE001 - say why it could not go back; the failed version is still not tried again
        how = f"could not go back: {type(e).__name__}: {e}"[:300]
    s["rollback"] = {"kind": kind, "from": frm, "to": to, "why": why[:400], "result": how, "at": int(time.time())}
    s["last_result"] = f"{kind} {to} failed its self-test: {how}"[:400]
    return act


def stamp_selftest(res: dict, data: str, mine=None) -> dict:
    """What a beta box reports (release/beta_gate.py reads it): the self-test result also names the program that ran it and
    the answers version the install held at that moment, beside the data release selftest.run already names."""
    res["program"] = str(mine or "") or None
    try:
        with open(lists_state_file(data), encoding="utf-8") as f:
            ls = json.load(f)
        res["lists_version"] = None if ls.get("quarantine") else ls.get("version")
    except (OSError, ValueError, AttributeError):
        res["lists_version"] = None
    return res


def verify(data: str, *, platform: str, program: list, port: int, state: str, has_se: bool = False, run=None,
           runner=subprocess.run, popen=None, current=current_release, now=None, mine=None) -> str | None:
    """After an update's restart, once the engine has reported ready (state "ready") or not (the engine exited or timed
    out): test it, and go back when it fails. -> None (passed, or nothing to test), "restart" or "handed-over". The marker is
    cleared before anything runs, so one failed test is never repeated by the next start."""
    s = load(data)
    v = s.pop("verify", None)
    if not isinstance(v, dict):
        return None
    save(data, s)
    if v.get("kind") == "lists":
        # the answers part is taken in by the engine now, which takes minutes (hours on a slow disk): never waited for here, the
        # start must go on. The next look (due(): lists_pending) waits for it and tests it. Nothing is switched off for being slow.
        s["lists_pending"] = {"version": str(v.get("to")), "since": int(time.time()), "checked": 0, "why": "taken in after the restart"}
        save(data, s)
        return None
    stale = (now or time.time()) - float(v.get("at") or 0) > 7 * DAY
    took = (v.get("kind") != "program" or mine is None or parse_version(mine) == parse_version(v.get("to"))) and \
           (v.get("kind") != "data" or current(data) == v.get("to"))
    if stale or not took:                                  # the update never took (a hand-over that failed, a week-old marker): nothing to test
        return None
    if state != "ready":
        res = {"ok": False, "at": int(time.time()), "ms": 0, "checks": [{"name": "engine ready", "status": "fail", "ms": 0,
               "why": f"the engine did not become ready ({state})"}]}
    else:
        import selftest
        res = (run or selftest.run)(port, data, current(data), has_se=has_se, quarantined=bool(quarantined(data)))
    res["kind"] = v.get("kind")
    stamp_selftest(res, data, mine)
    s["selftest"] = res
    act = None
    if v.get("kind") == "program" and in_window(s, now or time.time()):
        s["followup"] = True                               # updated in the night window: the rest of the night's check (data, answers) follows once the engine is up
    if res.get("update_ok", res.get("ok")):                # missing answers alone do not undo a good update
        finish_verify(base_of(data), v)
    else:
        import selftest
        act = revert(data, s, v, selftest.summary(res), platform=platform, program=program, runner=runner, popen=popen, current=current)
    save(data, s)
    return act


def lists_verify(data: str, s: dict, version, *, port: int, platform: str, program: list, has_se: bool = False, run=None,
                 wait=wait_inbox, runner=subprocess.run, current=current_release) -> str | None:
    """A new answers file that needs no restart: wait for the engine to take it in, test it in place, and switch it off only
    when it REALLY fails: the engine refused a part, or it does not answer the fixed searches after taking it in. A take-in
    that is only slow is "not yet": s["lists_pending"] is kept and the next look (due() asks for one) tests it later.
    -> "restart" when it was switched off, else None."""
    import selftest
    why = wait(data)
    if why.startswith("pending:"):
        prev = s.get("lists_pending") if isinstance(s.get("lists_pending"), dict) else {}
        s["lists_pending"] = {"version": str(version), "since": prev.get("since") or int(time.time()), "checked": int(time.time()), "why": why[:300]}
        return None
    s.pop("lists_pending", None)
    res = None
    if not why:
        res = (run or selftest.run)(port, data, current(data), has_se=has_se, quarantined=bool(quarantined(data)))
        if not res.get("update_ok", res.get("ok")):
            why = selftest.summary(res)
    if res is None:
        res = {"ok": False, "at": int(time.time()), "ms": 0, "checks": [{"name": "answers taken in", "status": "fail", "ms": 0, "why": why}]}
    res["kind"] = "lists"
    stamp_selftest(res, data)
    s["selftest"] = res
    if res.get("update_ok", res.get("ok")):
        return None
    return revert(data, s, {"kind": "lists", "to": version, "from": None}, why, platform=platform, program=program, runner=runner,
                  current=current)


def heal_wanted(data: str, s: dict) -> bool:
    """An install that v0.4.24-v0.4.25 switched the answers off only because the take-in was slow (the recorded reason is the old
    timeout): it clears that by itself, fetches the answers again and takes them in (check() below)."""
    r = s.get("rollback")
    return bool(quarantined(data)) and isinstance(r, dict) and r.get("kind") == "lists" and str(r.get("why") or "").startswith(OLD_TIMEOUT_WHY)


def heal(data: str, s: dict) -> None:
    """The answers file that was switched off for a slow take-in may be tried again: it is taken off the failed list and the
    quarantine stays until lists_update has fetched it afresh (that is what clears it, and holds the part outside the inbox until
    the engine has started again with the answers on)."""
    v = quarantined(data)
    f = s.get("failed")
    if isinstance(f, dict) and isinstance(f.get("lists"), list):
        f["lists"] = [x for x in f["lists"] if x != v]
        if not f["lists"]:
            f.pop("lists")
    s["rollback"] = dict(s["rollback"], healed=int(time.time()), result=str(s["rollback"].get("result") or "") + " (healed: fetched again)")


_NETWORK_ERR_RE = re.compile(
    r"getaddrinfo failed"
    r"|temporary failure in name resolution"
    r"|name or service not known"
    r"|nodename nor servname provided"
    r"|network is unreachable"
    r"|no route to host"
    r"|host is unreachable"
    r"|connection refused"
    r"|connection reset"
    r"|connection timed out"
    r"|timed out"
    r"|urlopen error"
    r"|couldn't resolve host"
    r"|could not resolve host"
    r"|failed to connect",
    re.IGNORECASE,
)
_NON_NETWORK_ERR_RE = re.compile(
    r"http error [45]\d\d|signature|sha256|checksum|self-test|no update path",
    re.IGNORECASE,
)


def is_network_error(exc: BaseException | None, why: str = "") -> bool:
    """True when an update part failed solely on a network/DNS/connect error, not a refusal or self-test."""
    if isinstance(exc, urllib.error.HTTPError):
        return False
    if isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError, socket.gaierror)):
        return True
    text = f"{exc or ''} {why or ''}"
    if _NON_NETWORK_ERR_RE.search(text):
        return False
    return bool(_NETWORK_ERR_RE.search(text))


# ================================================================================================ one check
def check(base: str, data: str, *, platform: str, mine: str, app_dir: str, program: list, source: str, pubkey: str,
          fetch=None, opener=None, runner=subprocess.run, now=None, port: int | None = None, has_se: bool = False,
          selftest_run=None, wait=wait_inbox, addon_skip=()) -> str | None:
    """Data first, then the program (see step 4). -> None, "restart" (the caller stops the engine and exits EXIT_RESTART) or
    "handed-over" (Windows: the setup program takes over and closes this program). port: the running engine's, for the
    in-place test of a new answers file."""
    s = load(data)
    s.update(requested=False, last_check=now or time.time())
    s.pop("followup", None)
    # on record at once: a data update can take many minutes (rc15 -> rc16 is 2 GB), and until this save `autoupdate status`
    # showed no check at all (the regression suite's LIF-007 gave up after 150 s, 2026-11-23)
    save(data, dict(s, last_result="checking now (started " + time.strftime("%H:%M", time.localtime(s["last_check"])) + ")"))
    ch = channel_of(s)
    result, act = [], None
    part_net_err = {}
    # 1. an answers part that was "not yet": look at it again (waits while the engine makes progress); only a real failure
    #    switches the answers off
    if isinstance(s.get("lists_pending"), dict):
        if port:
            save(data, s)
            back = lists_verify(data, s, s["lists_pending"].get("version"), port=port, platform=platform, program=program, has_se=has_se,
                                run=selftest_run, wait=wait, runner=runner)
            if back:
                s.pop("network_retry", None)
                s["last_result"] = "answers file failed its self-test: switched off"
                save(data, s)
                return back
            if not s.get("lists_pending"):
                result.append("answers file taken in and tested")
        else:
            s.pop("lists_pending", None)                   # no running engine to ask: nothing to test here
    # 2. NOTHING restarts the engine while it is taking answers in (a restart killed buildbox's take-in half way, 2026-11-16)
    if intake_running(data):
        s["last_result"] = "; ".join(result + ["the answers are being taken in: other updates wait"])[:400]
        save(data, s)
        return None
    # 3. self-heal: answers switched off by v0.4.24-v0.4.25 only because the take-in was slow
    if heal_wanted(data, s):
        heal(data, s)
        result.append("answers switched off for a slow take-in: fetched again")
    # 4. the data BEFORE the program (2026-12-09): a program may need a file only a newer release holds, and one that cannot
    #    start the engine never reaches this check again. A release that needs a newer program says so itself (needs_program)
    #    and is refused by the old one: the program below then goes first, and the data follows at the next check.
    try:
        before = current_release(data)
        d = data_update(data, program, source, pubkey, platform, runner, channel=ch, skip=failed_list(s, "data"))
        s["data"] = d
        part_net_err["data"] = False
        if d["action"] == "restart":
            result.append(f"data -> {d.get('release')}")
            act = act or "restart"
            if (s.get("verify") or {}).get("kind") != "program":   # a program under test (it refused the old release and this check fetched the new one) keeps its own test
                begin_verify(s, "data", before, d.get("release"))
            s["followup"] = True                       # the program is looked at once this release has started and passed its test
    except Exception as e:  # noqa: BLE001
        s["data"] = {"action": "failed", "why": f"{type(e).__name__}: {e}"[:300]}
        part_net_err["data"] = is_network_error(e, s["data"]["why"])
        result.append("data update failed")
    if s.get("addons", True) is not False:            # "addons": false in the state file: none installed for you
        try:
            a = addons_update(data, program, source, pubkey, platform, runner, skip=addon_skip)
            s["addon_result"] = a
            if a["action"] == "restart":
                part_net_err["addons"] = False
                result.append("add-ons " + ", ".join(a["installed"]))
                act = act or "restart"
                if not s.get("verify"):                # a data release's test covers the add-ons it restarts with
                    begin_verify(s, "addons", None, ",".join(a["installed"]), names=a["installed"])
        except Exception as e:  # noqa: BLE001
            s["addon_result"] = {"action": "failed", "why": f"{type(e).__name__}: {e}"[:300]}
            part_net_err["addons"] = is_network_error(e, s["addon_result"]["why"])
            result.append("add-on update failed")
        try:
            li = lists_update(data, program, source, platform, runner, channel=ch, skip=failed_list(s, "lists"))
            s["lists_result"] = li
            part_net_err["lists"] = False
            if li.get("lists") == "skipped":           # answers not taken in is an error, never "up to date"
                result.append(f"ERROR lists skipped: {li.get('why')}"[:200])
            if li.get("lists") == "fetched":
                result.append(f"lists {li.get('version')}")
                if li.get("was_quarantined"):          # the engine runs with the answers off: it starts again to take them
                    act = act or "restart"
                    if not s.get("verify"):
                        begin_verify(s, "lists", None, li.get("version"))
                elif port and act is None:
                    save(data, s)                      # the test takes minutes: what happened so far is on record
                    back = lists_verify(data, s, li.get("version"), port=port, platform=platform, program=program, has_se=has_se,
                                        run=selftest_run, wait=wait, runner=runner)
                    if back:
                        result.append(f"lists {li.get('version')} failed its self-test: switched off")
                        act = back
        except Exception as e:  # noqa: BLE001
            s["lists_result"] = {"lists": "failed", "why": f"{type(e).__name__}: {e}"[:300]}
            part_net_err["lists"] = is_network_error(e, s["lists_result"]["why"])
            result.append("lists update failed")
    if act is None:
        try:
            p = program_update(base, platform, mine, app_dir, latest_release(fetch, ch), opener, runner, skip=program_skip(s, current_release(data)), data=data)
            s["program"] = p
            part_net_err["program"] = False
            if p["action"] != "none":
                result.append(f"program {mine} -> {p['version']}")
                act = p["action"]
                begin_verify(s, "program", mine, p["version"], **({"setup": p["setup"]} if p.get("setup") else {}))
        except Exception as e:  # noqa: BLE001 - an update that fails leaves everything as it was
            s["program"] = {"action": "failed", "why": f"{type(e).__name__}: {e}"[:300]}
            part_net_err["program"] = is_network_error(e, s["program"]["why"])
            result.append("program check failed")
    # If every checked part failed solely on a network error, retry sooner instead of waiting a whole day.
    if act is None and part_net_err and all(part_net_err.values()):
        prev = s.get("network_retry")
        count = (int(prev.get("count") or 0) if isinstance(prev, dict) else 0) + 1
        if count <= NETWORK_RETRY_MAX:
            s["network_retry"] = {"count": count, "at": int(s["last_check"] + NETWORK_RETRY_S)}
            result.append(f"network retry {count}/{NETWORK_RETRY_MAX} in {NETWORK_RETRY_S // 60} min")
        else:
            s.pop("network_retry", None)
    else:
        s.pop("network_retry", None)
    s["last_result"] = "; ".join(result) or "up to date"
    save(data, s)
    try:
        import doctor
        doctor.maybe_send_health(data, port=port or 8090, version=mine, platform=platform,
                                 frozen=getattr(sys, "frozen", False), now=now)
    except Exception:  # noqa: BLE001
        pass
    return act


class Lock:
    """One check at a time per install (a lock folder; one older than 8 hours is a leftover)."""

    def __init__(self, data: str):
        self.p, self.owned = os.path.join(data, "state", "autoupdate.lock"), False

    def __enter__(self):
        os.makedirs(os.path.dirname(self.p), exist_ok=True)
        try:
            os.mkdir(self.p)
        except FileExistsError:
            if time.time() - os.path.getmtime(self.p) < 8 * 3600:
                return None                                # held by another check: its lock is left alone
            try:
                os.rmdir(self.p)
                os.mkdir(self.p)
            except OSError:
                return None
        self.owned = True
        return self

    def __exit__(self, *exc):
        if self.owned:
            try:
                os.rmdir(self.p)
            except OSError:
                pass
            self.owned = False
        return False


def loop(data: str, stop, on_action, run_check, started=None, tick: float = 60.0, jitter=random.random) -> None:
    """The `start` process's thread: every minute, a check when one is due; on_action(act) for restart/handed-over.
    stop: a threading.Event."""
    started = started or time.time()
    first = True
    while not stop.wait(tick if not first else min(tick, 5.0)):
        first = False
        s = load(data)
        if not due(s, time.time(), started):
            continue
        if not s.get("requested"):
            time.sleep(jitter() * 60)                     # a minute's spread: not every install at the same second
        with Lock(data) as held:
            if held is None:
                continue
            act = run_check()
        if act:
            on_action(act)
            return


def out(text: str) -> None:
    if sys.stdout is not None:                             # the windowed tray has no console
        print(text, flush=True)


RESCUE_EVERY_S = 3600                                      # a crashing engine is restarted every few seconds: check hourly


def rescue(data: str, run_check, now=None, first_refusal: bool = False) -> str | None:
    """The engine stopped before it was ready (a release whose engine cannot start here): one check, at most hourly,
    so a broken release can still be replaced by the next one. -> what check() returned, or None.
    first_refusal: this program refused the installed release (it never started the engine). The FIRST start of a program
    under test is let through the hourly limit: the check that put the program in place was minutes ago, and without this
    a Windows box (whose new program cannot be asked beforehand) went straight to four refusals and back."""
    s = load(data)
    now = now or time.time()
    v = s.get("verify") if isinstance(s.get("verify"), dict) else {}
    first = first_refusal and v.get("kind") == "program" and int(v.get("starts") or 0) <= 1
    if not enabled(s) or (now - float(s.get("last_check") or 0) < RESCUE_EVERY_S and not s.get("requested") and not first):
        return None
    with Lock(data) as held:
        if held is None:
            return None
        return run_check()


def command(action: str, data: str, value=None) -> int:
    """`logout-search autoupdate status|on|off|now|at HOUR|addons on|off --dest DATA`."""
    s = load(data)
    if action == "at":
        try:
            h = int(value)
            assert 0 <= h <= 23
        except (TypeError, ValueError, AssertionError):
            out("autoupdate at HOUR: 0-23, the start of the two-hour window")
            return 2
        s["at_hour"] = h
        save(data, s)
        out(f"daily check between {h:02d}:00 and {(h + 2) % 24:02d}:00")
        return 0
    if action == "channel":
        if value is None:
            out(channel_of(s))
            return 0
        if value not in CHANNELS:
            out("channel stable|beta: stable follows the releases everyone gets; beta gets the next one a day early")
            return 2
        s["channel"] = value
        s["requested"] = True                              # the running engine checks within a minute
        save(data, s)
        out(f"channel: {value}" + (" (the next version arrives here before it reaches everyone)" if value == "beta" else ""))
        return 0
    if action == "addons":
        if value not in ("on", "off"):
            out("autoupdate addons on|off")
            return 2
        s["addons"] = value == "on"
        save(data, s)
        out("add-ons are " + ("installed and kept up to date" if value == "on" else "left as they are"))
        return 0
    if action in ("on", "off"):
        s["enabled"] = action == "on"
        save(data, s)
        out("automatic updates are " + ("on" if action == "on" else "off"))
        return 0
    if action == "now":
        s["requested"] = True
        save(data, s)
        out("asked: the running engine checks within a minute (see `autoupdate status`)")
        return 0
    out(json.dumps({"enabled": enabled(s), "channel": channel_of(s), "at_hour": at_hour(s), "addons": s.get("addons", True) is not False,
                    **{k: s.get(k) for k in ("last_check", "last_result", "program", "data", "addon_result", "lists_result",
                                             "selftest", "rollback", "failed")}},
                     indent=1, sort_keys=True))
    return 0
