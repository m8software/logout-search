#!/usr/bin/env python3
"""Build the one-folder bundle of logout search for the system this runs on (gate T7): `logout-search`
(installer/logout_search.py) with Python, the engine (serve/api), install.py, the update tools and the libraries inside.

    python build.py [--out DIR] [--no-smoke]

Needs the packages in requirements.txt (PyInstaller and what the engine imports), the same versions the engine image pins.
Writes DIR/logout-search-<system>-<arch>/ (the folder people unpack), DIR/logout-search-<system>-<arch>.{tar.gz|zip} and
DIR/SHA256SUMS, then runs the built program: `version`, `engine --check-imports` (every library loads), and the dry runs of
`autostart` and `host register` against a fake install. A bundle that fails any of them is not kept.

Systems: Linux x86_64, Windows x86_64, macOS arm64 (onnxruntime 1.30 publishes no macOS x86_64 wheel). The CI workflow
(tools/public-repo/root/.github/workflows/bundle.yml) runs this on all three and attaches the results to a release.
"""
import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALLER = os.path.dirname(HERE)
SEARCH = os.path.dirname(INSTALLER)
ENGINE = os.path.join(SEARCH, "serve", "api")
RELEASE = os.path.join(SEARCH, "release")
NEWS = os.path.join(SEARCH, "news")
# update_common imports trgm from here at run time (sys.path), which the analysis cannot see: named below (2026-11-23, buildbox:
# "No module named 'trgm'" patching lookup.sqlite)
LOOKUP_TOOLS = os.path.join(SEARCH, "tools", "sqlite_lookups")

# what the engine image copies: the one list, serve/api/engine-files.txt, less the build-only lines (a second word "build");
# shipped on disk so search_api.py runs as a file. A name ending in "/" is a folder.
def _engine_list() -> list:
    out = []
    with open(os.path.join(ENGINE, "engine-files.txt"), encoding="utf-8") as f:
        for line in f:
            w = line.split()
            if w and not w[0].startswith("#") and w[1:2] != ["build"]:
                out.append(w[0])
    return out


ENGINE_FILES = [n for n in _engine_list() if not n.endswith("/")]
ENGINE_DIRS = [n.rstrip("/") for n in _engine_list() if n.endswith("/")]
# the collectors `start` runs beside the engine (news, scores, weather), shipped on disk like the engine's own files.
# sports_personal.py is not part of the public copy and never shipped: sports.py runs on the cleared open sources without it
NEWS_FILES = ["poller.py", "sports.py", "wxall.py", "fx.py", "recalls.py", "quakes.py", "newsdb.py", "schema-sqlite.sql", "feeds-public.tsv"]
# analysed with the launcher so every library and standard-library module they import is in the bundle
ANALYSED = [os.path.join(INSTALLER, "logout_search.py"), os.path.join(ENGINE, "search_api.py"), os.path.join(ENGINE, "native_host.py"),
            os.path.join(ENGINE, "rtc_peer.py"), os.path.join(ENGINE, "av_absent.py"), os.path.join(INSTALLER, "install.py"), os.path.join(RELEASE, "update_fetch.py"), os.path.join(RELEASE, "update_apply.py"),
            os.path.join(INSTALLER, "autoupdate.py"), os.path.join(INSTALLER, "selftest.py"), os.path.join(INSTALLER, "doctor.py"), os.path.join(INSTALLER, "firstrun.py"), os.path.join(INSTALLER, "mcp_server.py")] + [os.path.join(NEWS, f) for f in ("poller.py", "sports.py", "wxall.py", "fx.py", "recalls.py", "quakes.py", "newsdb.py")]
ICON = os.path.join(HERE, "logout-search.ico")
COLLECT_ALL = ["onnxruntime", "tokenizers", "tantivy",
               "aiortc", "aioice", "pylibsrtp", "google_crc32c", "qrcode"]      # the peer (other devices pair through it)


def system_name() -> str:
    s = {"linux": "linux", "win32": "windows", "darwin": "macos"}.get(sys.platform, sys.platform)
    m = platform.machine().lower()
    arch = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "arm64", "aarch64": "arm64"}.get(m, m)
    return f"{s}-{arch}"


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def release_version() -> str:
    """The version this build carries (installer/autoupdate.py compares it with the latest release): the tag of a release
    build (GITHUB_REF_NAME=v0.4.3 -> 0.4.3, or LOGOUT_VERSION), else "dev", which never updates itself."""
    v = os.environ.get("LOGOUT_VERSION") or ""
    ref = os.environ.get("GITHUB_REF_NAME") or ""
    if not v and os.environ.get("GITHUB_REF_TYPE") == "tag" and re.fullmatch(r"v\d+\.\d+(\.\d+)?", ref):
        v = ref[1:]
    return v or "dev"


def stage_engine(stage: str) -> str:
    with open(os.path.join(stage, "version.txt"), "w", encoding="utf-8") as f:
        f.write(release_version() + "\n")
    eng = os.path.join(stage, "engine")
    os.makedirs(eng)
    for f in ENGINE_FILES:
        shutil.copy2(os.path.join(ENGINE, f), eng)
    for d in ENGINE_DIRS:
        shutil.copytree(os.path.join(ENGINE, d), os.path.join(eng, d))
    news = os.path.join(stage, "news")
    os.makedirs(news)
    for f in NEWS_FILES:
        shutil.copy2(os.path.join(NEWS, f), news)
    return eng


def pyinstaller(stage: str, work: str, dist: str) -> None:
    import importlib.util
    import PyInstaller.__main__ as pim
    if importlib.util.find_spec("av") is not None:
        raise SystemExit("build: PyAV (`av`) is installed here and would be bundled: run `pip uninstall -y av` first "
                         "(it is FFmpeg with GPL codecs; the peer uses serve/api/av_absent.py in its place)")
    args = ["--noconfirm", "--clean", "--onedir", "--name", "logout-search", "--console", "--icon", ICON,
            "--workpath", work, "--distpath", dist, "--specpath", work,
            "--paths", INSTALLER, "--paths", RELEASE, "--paths", ENGINE, "--paths", LOOKUP_TOOLS, "--hidden-import", "trgm",
            "--add-data", f"{os.path.join(stage, 'engine')}{os.pathsep}engine",
            "--add-data", f"{os.path.join(stage, 'news')}{os.pathsep}news", "--paths", NEWS,
            "--hidden-import", "feedparser", "--hidden-import", "defusedxml.ElementTree", "--hidden-import", "certifi", "--hidden-import", "zstandard",
            "--collect-data", "certifi", "--hidden-import", "tzdata", "--collect-all", "tzdata",
            "--add-data", f"{os.path.join(stage, 'version.txt')}{os.pathsep}.",
            "--hidden-import", "numpy", "--hidden-import", "websockets",
            "--exclude-module", "av"]               # PyAV is FFmpeg (GPL codecs): never in the bundle, av_absent.py stands in
    for m in COLLECT_ALL:
        args += ["--collect-all", m]
    args += ANALYSED
    print("pyinstaller " + " ".join(args), flush=True)
    pim.run(args)


def setup_exe(archive: str, work: str, out: str) -> str:
    """Windows: logout-search-setup.exe, one file that holds the bundle's zip, unpacks it once and runs the program's
    setup (setup_stub.py). What a person downloads: nothing to unzip, nothing to type."""
    w = os.path.join(work, "setup")
    shutil.rmtree(w, ignore_errors=True)
    os.makedirs(w)
    payload = os.path.join(w, "logout-search.zip")
    shutil.copyfile(archive, payload)
    r = subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--console",
                        "--name", "logout-search-setup", "--icon", ICON, "--workpath", os.path.join(w, "work"), "--distpath", out,
                        "--specpath", w, "--add-data", f"{payload}{os.pathsep}.", os.path.join(HERE, "setup_stub.py")])
    exe = os.path.join(out, "logout-search-setup.exe" if sys.platform == "win32" else "logout-search-setup")
    if r.returncode or not os.path.isfile(exe):
        raise SystemExit("build: the one-file setup program was not produced")
    # its own test: unpack to a throwaway folder (no setup run) and start the program that came out
    with tempfile.TemporaryDirectory() as t:
        u = subprocess.run([exe, "--dest", os.path.join(t, "ls"), "--no-run"], capture_output=True, text=True, timeout=600)
        got = exe_in(os.path.join(t, "ls", "app"))
        print(f"  $ logout-search-setup --no-run -> {u.returncode}")
        if u.returncode or not os.path.isfile(got):
            print(u.stdout[-1500:], u.stderr[-1500:])
            raise SystemExit("smoke: the setup program did not unpack the bundle")
        v = subprocess.run([got, "version"], capture_output=True, text=True, timeout=300)
        assert v.returncode == 0 and json.loads(v.stdout)["frozen"] is True, (v.stdout, v.stderr)
    return exe


def tray_exe(folder: str, work: str) -> None:
    """Windows: logout-search-tray.exe beside the program, windowed (no console): the tray icon that runs the engine, the
    target of the Start menu entries and of start-at-sign-in (installer/tray_win.py, standard library only).
    One folder, not one file (2026-11-14: Defender quarantined the one-file tray as Trojan:Win32/Bearfoos.A!ml; a
    one-file program unpacks itself to a temporary folder at every start, which that model counts against it). Its
    libraries go in _tray beside the program's own _internal."""
    out = os.path.join(work, "tray-dist")
    shutil.rmtree(out, ignore_errors=True)
    r = subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--windowed",
                        "--contents-directory", "_tray", "--name", "logout-search-tray", "--icon", ICON,
                        "--workpath", os.path.join(work, "tray"), "--distpath", out, "--specpath", os.path.join(work, "tray"),
                        os.path.join(INSTALLER, "tray_win.py")])
    built = os.path.join(out, "logout-search-tray")
    if r.returncode or not os.path.isfile(os.path.join(built, "logout-search-tray.exe")):
        raise SystemExit("build: logout-search-tray.exe was not produced")
    for name in os.listdir(built):                         # logout-search-tray.exe and _tray/, beside the program
        dest = os.path.join(folder, name)
        if os.path.exists(dest):
            raise SystemExit(f"build: the tray's {name} would overwrite the program's")
        shutil.move(os.path.join(built, name), dest)
    shutil.copyfile(ICON, os.path.join(folder, "logout-search.ico"))


def exe_in(folder: str) -> str:
    return os.path.join(folder, "logout-search.exe" if sys.platform == "win32" else "logout-search")


LLAMA_EXE = "llama-server.exe" if sys.platform == "win32" else "llama-server"


def add_llama(src: str, dest: str) -> None:
    """llama.cpp's server and its libraries (the CPU variants it picks from at start) -> _internal/llama/, with its licences.
    Linux keeps the library links (libllama.so.1 -> libllama.so.1.2.0): the tar carries them, the updater accepts links that stay
    inside the folder. Nothing else of llama.cpp is shipped."""
    if not os.path.isfile(os.path.join(src, LLAMA_EXE)):
        raise SystemExit(f"build: LOGOUT_LLAMA_DIR={src} holds no {LLAMA_EXE}")
    for need in ("LICENSE", "LICENSE-llama.cpp-third-party"):
        if not os.path.isfile(os.path.join(src, need)):
            raise SystemExit(f"build: {src}/{need} is missing: llama.cpp is shipped only with its licences")
    shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(src, dest, symlinks=True)
    print(f"  llama.cpp: {src} -> {dest} ({sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(dest) for f in fs if not os.path.islink(os.path.join(d, f))) / 1e6:.0f} MB)")


def smoke(folder: str) -> None:
    exe = exe_in(folder)
    env = dict(os.environ, ORT_DISABLE_TELEMETRY="1")

    def run(*args, **kw):
        r = subprocess.run([exe, *args], capture_output=True, text=True, env={**env, **kw.get("env", {})}, timeout=600)
        print(f"  $ logout-search {' '.join(args)} -> {r.returncode}")
        if r.returncode:
            print(r.stdout[-2000:], r.stderr[-2000:])
            raise SystemExit(f"smoke: `{' '.join(args)}` exited {r.returncode}")
        return r.stdout

    v = json.loads(run("version"))
    assert v["frozen"] is True, v
    assert v["launcher"] == release_version(), (v["launcher"], release_version())   # the tag reached the program
    print(f"  version: {v['launcher']}")
    srv = os.path.join(folder, "_internal", "llama", LLAMA_EXE)
    if os.path.isfile(srv):                               # the translation server starts from the bundle on this system
        r = subprocess.run([srv, "--version"], capture_output=True, text=True, timeout=120)
        print(f"  $ llama-server --version -> {r.returncode} {(r.stdout + r.stderr).strip().splitlines()[-1:]}")
        if r.returncode:
            raise SystemExit(f"smoke: the bundled llama-server does not start: {(r.stdout + r.stderr)[-1500:]}")
    imp = json.loads(run("engine", "--check-imports"))
    sv = tuple(int(x) for x in imp["sqlite"].split("."))
    if sv < (3, 43) or not imp.get("fts5_contentless_delete"):
        raise SystemExit(f"smoke: the bundle's SQLite {imp['sqlite']} cannot read the release's place index (needs 3.43+)")
    assert "search_api.py" in imp["engine_files"] and "ranker.json" in imp["engine_files"], imp
    print("  libraries: " + ", ".join(f"{k} {imp[k]}" for k in ("numpy", "tantivy", "onnxruntime", "tokenizers")))
    with tempfile.TemporaryDirectory() as t:              # the updater is in the bundle and answers
        au = json.loads(run("autoupdate", "status", "--dest", t))
        assert au["enabled"] is True and au["channel"] == "stable", au
        doc = run("doctor", "--dest", t, "--port", "1")      # the report is in the bundle and works with no engine and no install
        assert "logout search doctor" in doc and "engine: not running" in doc, doc
        mcp = subprocess.run([exe, "mcp", "--port", "1"], capture_output=True, timeout=60, input=(           # the AI-app connector: in the bundle, lists its tool,
            b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"smoke","version":"0"}}}\n'
            b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n'
            b'{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"web_search","arguments":{"query":"wikipedia"}}}\n')).stdout
        got = {m["id"]: m for m in map(json.loads, mcp.splitlines())}                                          # and with no engine says so (never another machine)
        assert got[2]["result"]["tools"][0]["name"] == "web_search" and got[3]["result"]["isError"] is True \
            and "not running" in got[3]["result"]["content"][0]["text"], mcp
    imp_z = json.loads(run("engine", "--check-imports"))
    assert imp_z.get("zstd") is True, imp_z                 # a zstd release (the publisher's default) unpacks as it downloads
    net = json.loads(run("net-check"))                   # HTTPS with certificates checked, as setup and the updater need
    assert net["https"] is True, net
    print(f"  https: ok (certificates: {net['certificates']})")
    for c in ("news", "sports", "weather"):              # each collector and its libraries load (they run beside the engine)
        assert json.loads(run("collect", c, "--check"))["ok"] is True
    peer = json.loads(run("peer", "--check"))            # the peer's libraries load, without PyAV
    assert peer.get("aiortc") and peer.get("qr") is True, peer
    plan = run("setup", "--print", "--dest", os.path.join(tempfile.gettempdir(), "logout-search-smoke"))
    if sys.platform == "win32":                           # the tray icon appears, and goes, on this machine
        t = subprocess.run([os.path.join(folder, "logout-search-tray.exe"), "--selftest"], capture_output=True, text=True, timeout=120)
        print(f"  $ logout-search-tray --selftest -> {t.returncode}")
        if t.returncode:
            raise SystemExit(f"smoke: the tray icon failed: {t.stdout[-800:]} {t.stderr[-800:]}")
    assert "copy" in plan and "hf:logoutsearch/logout-search" in plan and "pair" in plan, plan
    with tempfile.TemporaryDirectory() as t:
        base = os.path.join(t, "base")
        rel = os.path.join(base, "releases", "fx-1")
        os.makedirs(os.path.join(rel, "models", "rerank-turbo"))
        with open(os.path.join(rel, "manifest.json"), "w") as f:
            json.dump({"release": "fx-1", "engine": {"reranker": {"cpu": "models/rerank-turbo"}}}, f)
        for n in ("tokenizer.json", "model.onnx"):
            open(os.path.join(rel, "models", "rerank-turbo", n), "w").close()
        sys.path.insert(0, RELEASE)
        import release_ptr
        release_ptr.set_pointer(base, "current", "fx-1")
        out = run("start", "--dest", base, "--print-env", "--format", "json")
        e = json.loads(out)
        assert e["SEARCH_API_BIND"] == "127.0.0.1" and e["SEARCH_RELEASE_ID"] == "fx-1", e
        run("autostart", "on", "--dest", base, "--print")
        home = os.path.join(t, "home")
        for d in (("home", ".config", "google-chrome"), ("home", "Library", "Application Support", "Google", "Chrome"),
                  ("home", "AppData", "Local", "Google", "Chrome")):
            os.makedirs(os.path.join(t, *d))
        run("host", "register", "--dest", base, "--print",
            env={"HOME": home, "XDG_CONFIG_HOME": os.path.join(home, ".config"), "USERPROFILE": home, "LOCALAPPDATA": os.path.join(home, "AppData", "Local"), "APPDATA": os.path.join(home, "AppData", "Roaming")})
        st = json.loads(run("status", "--dest", base))
        assert st["current"] == "fx-1", st


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default=os.path.join(HERE, "build", "out"))
    ap.add_argument("--no-smoke", action="store_true")
    a = ap.parse_args()
    name = f"logout-search-{system_name()}"
    build = os.path.join(HERE, "build")
    stage, work, dist = (os.path.join(build, d) for d in ("stage", "work", "dist"))
    for d in (stage, work, dist):
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d)
    stage_engine(stage)
    pyinstaller(stage, work, dist)
    folder = os.path.join(dist, "logout-search")
    if not os.path.isfile(exe_in(folder)):
        raise SystemExit(f"build: {exe_in(folder)} was not produced")
    so = os.environ.get("LOGOUT_SQLITE_SO", "")
    if so:                                                # Linux: the current SQLite built in bundle.yml, over the system's old one
        dest = os.path.join(folder, "_internal", "libsqlite3.so.0")
        if not os.path.isfile(dest):
            raise SystemExit(f"build: {dest} is not where the bundle keeps SQLite: cannot replace it")
        shutil.copyfile(so, dest)
        print(f"  SQLite: {so} -> {dest}")
    llama = os.environ.get("LOGOUT_LLAMA_DIR", "")
    if llama:                                             # translation answers: llama.cpp's server, built in bundle.yml
        add_llama(llama, os.path.join(folder, "_internal", "llama"))
    else:
        print("  llama.cpp: LOGOUT_LLAMA_DIR not set: this bundle has no translation server (translation stays off)")
    if sys.platform == "win32":
        tray_exe(folder, work)
    with open(os.path.join(folder, "README.txt"), "w", encoding="utf-8", newline="\n") as f:
        f.write("logout search: a web search engine that runs on your own computer.\n\n"
                "  logout-search install --source hf:logoutsearch/logout-search --pubkey ed25519:<key from the dataset page> --dest <folder>\n"
                "  logout-search start --dest <folder>              the engine answers on http://127.0.0.1:8090\n"
                "  logout-search autostart on --dest <folder>       start it at logon\n"
                "  logout-search host register --dest <folder>      connect the logout browser extension\n"
                "  logout-search update --dest <folder> --source hf:logoutsearch/logout-search --pubkey <key.pem>\n\n"
                "Licences: engine/NOTICE and engine/licenses/ (the engine), LICENSE (AGPL-3.0); the data carries its own.\n")
    if not a.no_smoke:
        print("smoke:", flush=True)
        smoke(folder)
    os.makedirs(a.out, exist_ok=True)
    final = os.path.join(a.out, name)
    shutil.rmtree(final, ignore_errors=True)
    shutil.move(folder, final)
    if sys.platform == "win32":
        archive = final + ".zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
            for d, _dirs, fs in os.walk(final):
                for fn in fs:
                    p = os.path.join(d, fn)
                    z.write(p, os.path.relpath(p, a.out))
    else:
        archive = final + ".tar.gz"
        with tarfile.open(archive, "w:gz") as t:
            t.add(final, arcname=name)
    made = [archive]
    if sys.platform == "win32" and not a.no_smoke:
        made.append(setup_exe(archive, work, a.out))
    sums = os.path.join(a.out, "SHA256SUMS")
    names = {os.path.basename(p) for p in made}
    lines = [ln for ln in (open(sums).read().splitlines() if os.path.isfile(sums) else []) if ln.split("  ")[-1] not in names]
    lines += [f"{sha256(p)}  {os.path.basename(p)}" for p in made]
    with open(sums, "w", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    size = sum(os.path.getsize(os.path.join(d, fn)) for d, _x, fs in os.walk(final) for fn in fs)
    print(f"built {final} ({size / 1e6:.0f} MB unpacked, {os.path.getsize(archive) / 1e6:.0f} MB archive)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
