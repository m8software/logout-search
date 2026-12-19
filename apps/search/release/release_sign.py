#!/usr/bin/env python3
"""release_sign.py — the release key signs on a separate box; the publishers ask it.

Two halves in one standard-library file (the publisher images have no more than that):

CLIENT (indexhost, inside the publish containers). A `--key` value that starts with `signer:` names a config file instead
of a PEM. hf_dataset.sign(), update_pkg.py and assemble.py sign() hand the body to `sign_remote()`, which runs
`ssh signer-user@signer-host` and checks the returned signature against the pinned public key before anything is written.
No private key is read. A plain PEM path behaves exactly as before.

    signer.conf (KEY=VALUE lines; relative paths are relative to the file, so the same folder works on the host and
    mounted into a container):
        SIGNER_HOST=...  SIGNER_USER=...  SIGNER_IDENTITY=id_ed25519  SIGNER_KNOWN_HOSTS=known_hosts
        SIGNER_PUBKEY=<64 hex or ed25519:hex>  [SIGNER_PORT=22] [SIGNER_TIMEOUT=60] [SIGNER_SSH="ssh"]

SERVER (the signer box, one ssh forced command per client key):
    command="python3 -I /opt/release-signer/release_sign.py serve --config /etc/release-signer/signer.json --role unattended",restrict ssh-ed25519 AAAA...
Protocol on stdin/stdout: one JSON header line {"v":1,"op":"sign","kind":K,"bytes":N}, then N bytes of the body; reply one
JSON line {"ok":true,"sig":"<base64 of 64 bytes>","sha256":...} or {"ok":false,"error":...}. op "pubkey" returns the key.

Why the BODY and not a digest: the installs verify pure Ed25519 over the whole manifest body (installer/install.py
ed25519_verify). A signature over a digest does not verify there, so the signer must be handed the body. That is also what
lets it read what it signs: it parses the body, decides what kind it is itself (the declared kind must agree), checks the
kind against its allow-list and the role's rate limit, and logs the sha256 of every request, allowed or refused.

What this does NOT do: a indexhost that is compromised can still ask for a signature, and gets one for anything the allow-list
for its role admits (a fake nightly lists manifest of an allowed release, a daily wiki release that changes only the wiki
text/vector files of an already signed release). It cannot take the key, cannot sign a new full release, an add-on or a
mirror map, cannot sign for a release the signer never signed, and every request is on a log it cannot edit.
docs/internal/SIGNER-DESIGN.md has the whole argument.
"""
import argparse
import base64
import fnmatch
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "installer"))
sys.path.insert(0, HERE)

PROTOCOL = 1
HEADER_MAX = 1024
DEFAULT_MAX_BYTES = 2 << 20             # the largest manifest on indexhost (2026-11-23) is 51,857 bytes; the daily one lists every file too
DAILY_RE = re.compile(r"^(?P<parent>.+)-w(?P<day>\d{8})$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
KINDS = ("lists", "release", "release-daily", "update", "package", "latest", "addon", "mirror-map", "maptiles")
# map tile releases (utility/maptiles/publish.py): exact file set and slug checks.
MAPTILES_FILES = frozenset(("basemap.pmtiles", "sprites-osm-bright.tar.gz", "manifest.json"))
MAPTILES_REGION_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
MAPTILES_RELEASE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
# Default per-kind rate budgets when signer.json does not override roles.<role>.rate.<kind>.
# Map tiles rebuild monthly, so default to a few signatures per 30-day rolling month.
KIND_DEFAULT_RATES = {"maptiles": {"hour": 2, "day": 2, "month": 4}}
# what a daily release may change against the release it continues (wiki_daily.py write_release_manifest copies the previous manifest)
DAILY_CHANGES = {"release", "created", "files", "total_bytes", "transport"}
# which files a daily may change: measured on the real chain rc16 -> -w20261122 -> -w20261123 (2026-11-24): the Wikipedia, sites and
# typo text indexes, both vector indexes (their codes/ids/offsets/ivf.json), and the four tables the daily rebuilds. The engine block, the
# models, ranker.json, kinds.sqlite, places and every other file stay fixed. signer.json can override both lists.
# signals.bin (owner 2026-12-06): the weekly Wikidata refresh replaces it in the Saturday daily (wiki_weekly.py apply). The rule above was
# measured before a weekly had ever been applied, so the first one (w20261205) was refused and no daily could be published after it.
DAILY_MUTABLE_PREFIXES = ["text/wiki/", "text/sites/", "text/typo/", "vectors/ivf/", "vectors/pages-ivf/"]
DAILY_MUTABLE_FILES = ["registry.sqlite", "lookup.sqlite", "facts.sqlite", "pictures.sqlite", "signals.bin"]
# A file a daily release may ADD to the release it continues, and only as these very bytes: path -> sha256. Never a change to a file
# the full release holds, never a removal, never another file. Each daily is compared with the FULL release in front of its -w<day>,
# so an entry is needed for as long as dailies continue a full release without the file; the next full release holds it and the entry goes.
# models/rerank-turbo/model.onnx (owner 2026-12-09): the fp32 reranker. The program loads only this file since and every published
# release held only model_int8.onnx, so no install could take a newer program (v0.4.54's install tests failed for it). The bytes are
# indexhost's ce-st3-fp32/model.onnx, the model every engine and builder already runs (docs/internal/reranker-determinism.md).
# areas.sqlite (owner 2026-12-11): the state, county and township outlines (US Census 2025, public domain), made by
# tools/outlines/build_outlines.py. Every engine and builder must run the code that knows the file before a release holds it.
# signer.json can override it ("daily_added_files": {} turns it off).
DAILY_ADDED_FILES = {"models/rerank-turbo/model.onnx": "d6a75115df7897eeddab1ed8c4ad0977b31802a8ac75a9685623488227b1e6e9",
                     "areas.sqlite": "fd375733f516213a8b052a87b4acc510033be29c2bdbb447997d147ec1aa4513"}

# A file a daily release may REPLACE, from these very bytes to these very bytes: path -> [sha256 in the full release, sha256 in the daily].
# The places files with the wider index (name_key/brand_key, city, lat, lon, owner 2026-12-18): the same rows (every table compared),
# only the two indexes differ, so the engine finds a chain in a town from the index. Needed for as long as dailies continue a full release
# that holds the old files; the next full release holds the new ones and the entries go. signer.json can override it ("daily_replaced_files": {}).
DAILY_REPLACED_FILES = {
    "places-osm.sqlite": ["2400eaca5791c55f35e5c0317714ff9e165c3f8ea32ceddb80e798e180e5d49e",
                          "24a40dcca2316352ed11c99770a9fda4062b4250d0b1b0d1eeb43dfead4a1d82"],
    "places-overture.sqlite": ["1415327b7980f35f67788f729c2112da8b4b64d353380574e85cdacef1b9f6df",
                               "b3d52915b0282f1293038217baa74d70016c69aa107032d6a27b7a3341ef3ed0"]}


class SignerError(Exception):
    pass


# ================================================================================================ what a body is
def classify(body: bytes) -> str:
    """The kind of a signed document, from its own fields. Raises SignerError for anything the publishers do not make."""
    try:
        doc = json.loads(body)
    except (ValueError, UnicodeDecodeError) as e:
        raise SignerError(f"the body is not JSON: {e}")
    if not isinstance(doc, dict):
        raise SignerError("the body is not a JSON object")
    k = doc.get("kind")
    if k == "lists":
        return "lists"
    if k == "addon":
        return "addon"
    if "tag" in doc and isinstance(doc.get("files"), dict) and "release" not in doc:
        return "mirror-map"
    if "manifest_sha256" in doc and "updates" in doc and "release" in doc:
        return "latest"
    if "to_manifest_sha256" in doc:
        return "update"
    if "from_release" in doc and "to_release" in doc and isinstance(doc.get("files"), list) and "release" not in doc:
        return "package"
    if "release" in doc and isinstance(doc.get("files"), list) and "from_release" in doc:
        return "release-daily" if DAILY_RE.match(str(doc["release"])) else "release"
    if ("format" in doc and "region" in doc and "release" in doc
            and isinstance(doc.get("files"), dict) and doc.get("kind") in (None, "maptiles")):
        return "maptiles"
    raise SignerError("the body is none of the documents the publishers sign")


# ================================================================================================ client
def is_remote(key) -> bool:
    return isinstance(key, str) and key.startswith("signer:")


def load_conf(key: str) -> dict:
    path = key[len("signer:"):]
    conf = {}
    try:
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                conf[k.strip()] = v.strip().strip('"')
    except OSError as e:
        raise SignerError(f"signer config {path}: {e}")
    d = os.path.dirname(os.path.abspath(path))
    for k in ("SIGNER_IDENTITY", "SIGNER_KNOWN_HOSTS"):
        if conf.get(k) and not os.path.isabs(conf[k]):
            conf[k] = os.path.join(d, conf[k])
    for k in ("SIGNER_HOST", "SIGNER_USER", "SIGNER_IDENTITY", "SIGNER_KNOWN_HOSTS", "SIGNER_PUBKEY"):
        if not conf.get(k):
            raise SignerError(f"signer config {path}: {k} is not set")
    conf["SIGNER_PUBKEY"] = conf["SIGNER_PUBKEY"].replace("ed25519:", "").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", conf["SIGNER_PUBKEY"]):
        raise SignerError(f"signer config {path}: SIGNER_PUBKEY is not 64 hex characters")
    return conf


def public_hex(key: str) -> str:
    return load_conf(key)["SIGNER_PUBKEY"]


def _verify(pubhex: str, body: bytes, sig: bytes) -> bool:
    if len(sig) != 64:
        return False
    try:
        import install as inst
        return inst.ed25519_verify(bytes.fromhex(pubhex), body, sig)
    except ImportError:
        pass
    der = bytes.fromhex("302a300506032b6570032100" + pubhex)
    with tempfile.NamedTemporaryFile(suffix=".der") as kf, \
            tempfile.NamedTemporaryFile() as bf, \
            tempfile.NamedTemporaryFile() as sf:
        kf.write(der)
        kf.flush()
        bf.write(body)
        bf.flush()
        sf.write(sig)
        sf.flush()
        r = subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-keyform", "DER",
                            "-inkey", kf.name, "-rawin", "-in", bf.name, "-sigfile", sf.name],
                           capture_output=True)
    return r.returncode == 0


def _ssh_cmd(conf: dict) -> list:
    cmd = shlex.split(conf.get("SIGNER_SSH", "ssh"))
    if os.path.basename(cmd[0]) == "ssh":
        cmd += ["-F", "/dev/null", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3",
                "-i", conf["SIGNER_IDENTITY"], "-o", "UserKnownHostsFile=" + conf["SIGNER_KNOWN_HOSTS"],
                "-p", conf.get("SIGNER_PORT", "22"), f"{conf['SIGNER_USER']}@{conf['SIGNER_HOST']}", "release-sign"]
    return cmd


def _ask(conf: dict, header: dict, body: bytes = b"") -> dict:
    line = (json.dumps(header, sort_keys=True) + "\n").encode()
    try:
        r = subprocess.run(_ssh_cmd(conf), input=line + body, capture_output=True, timeout=int(conf.get("SIGNER_TIMEOUT", "60")))
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SignerError(f"the signer is unreachable ({type(e).__name__}: {e}): nothing was signed")
    out = r.stdout.decode("utf-8", "replace").strip().splitlines()
    try:
        rep = json.loads(out[-1]) if out else None
    except ValueError:
        rep = None
    if not isinstance(rep, dict):
        raise SignerError(f"the signer gave no answer (exit {r.returncode}): {r.stderr.decode('utf-8', 'replace')[:300].strip()}")
    return rep


def sign_remote(key: str, body: bytes, kind: str = None) -> bytes:
    """A signature over `body` from the signer named by `signer:CONF`, verified against SIGNER_PUBKEY before it is returned."""
    conf = load_conf(key)
    kind = kind or classify(body)
    rep = _ask(conf, {"v": PROTOCOL, "op": "sign", "kind": kind, "bytes": len(body)}, body)
    if not rep.get("ok"):
        raise SignerError(f"the signer refused a {kind}: {rep.get('error')}")
    try:
        sig = base64.b64decode(rep["sig"], validate=True)
    except (KeyError, ValueError):
        raise SignerError("the signer's answer carries no signature")
    if rep.get("sha256") != hashlib.sha256(body).hexdigest() or not _verify(conf["SIGNER_PUBKEY"], body, sig):
        raise SignerError("the signer's signature does not verify with SIGNER_PUBKEY: not used")
    return sig


# ================================================================================================ server
class Signer:
    def __init__(self, config_path: str, role: str):
        try:
            self.cfg = json.load(open(config_path, encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise SignerError(f"cannot read {config_path}: {e}")
        if role not in self.cfg.get("roles", {}):
            raise SignerError(f"role {role!r} is not in {config_path}")
        self.role, self.r = role, self.cfg["roles"][role]
        self.state = self.cfg["state"]
        self.max_bytes = int(self.cfg.get("max_bytes", DEFAULT_MAX_BYTES))
        os.makedirs(self.state, mode=0o700, exist_ok=True)

    # ---- log: one JSON line per request, allowed or refused
    def log(self, **kv) -> None:
        rec = dict(ts=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), role=self.role,
                   peer=os.environ.get("SSH_CONNECTION", "-"), **kv)
        line = json.dumps(rec, sort_keys=True)
        try:
            with open(self.cfg.get("log") or os.path.join(self.state, "signer.log"), "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError as e:
            sys.stderr.write(f"release-signer: cannot write the log ({e})\n")
            raise SignerError("the log cannot be written: nothing is signed without a log")
        try:
            subprocess.run(["logger", "-t", "release-signer", line], timeout=5, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass

    # ---- the state: every release manifest this signer signed (or was told about with `seed`)
    def _index(self) -> list:
        p = os.path.join(self.state, "releases.jsonl")
        try:
            return [json.loads(x) for x in open(p, encoding="utf-8") if x.strip()]
        except OSError:
            return []

    def _known(self, release=None, sha=None):
        for e in reversed(self._index()):
            if (release is None or e["id"] == release) and (sha is None or e["sha256"] == sha):
                return e
        return None

    def _body_of(self, entry: dict) -> dict:
        return json.load(open(os.path.join(self.state, "bodies", entry["sha256"] + ".json"), encoding="utf-8"))

    def record_release(self, body: bytes, how: str) -> dict:
        doc, sha = json.loads(body), hashlib.sha256(body).hexdigest()
        os.makedirs(os.path.join(self.state, "bodies"), mode=0o700, exist_ok=True)
        with open(os.path.join(self.state, "bodies", sha + ".json"), "wb") as f:
            f.write(body)
        e = {"id": doc["release"], "sha256": sha, "how": how, "ts": int(time.time())}
        with open(os.path.join(self.state, "releases.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(e, sort_keys=True) + "\n")
        return e

    # ---- the allow-list, per kind
    def _glob(self, name: str, value, what: str) -> None:
        if not isinstance(value, str) or not any(fnmatch.fnmatchcase(value, g) for g in self.cfg.get("ids", {}).get(name, [])):
            raise SignerError(f"{what} {value!r} is not in the allow-list ids.{name}")

    def check(self, kind: str, body: bytes, doc: dict) -> dict:
        """Raise SignerError unless this body may be signed. -> {release: id} for the log."""
        if kind == "lists":
            import install as inst
            try:
                inst.check_lists_manifest(body)
            except Exception as e:  # noqa: BLE001 - whatever the installer's own check refuses
                raise SignerError(f"the installer's own check refuses this lists manifest: {e}")
            self._glob("lists_source", doc.get("source_release"), "source_release")
            for r in doc.get("fits_releases") or []:
                self._glob("lists_fits", r, "fits_releases entry")
            return {"release": doc.get("source_release")}
        if kind == "addon":
            if doc.get("name") not in self.cfg.get("addons", []):
                raise SignerError(f"add-on {doc.get('name')!r} is not in the allow-list")
            return {"release": doc.get("name")}
        if kind == "mirror-map":
            self._glob("mirror_tags", doc.get("tag"), "mirror tag")
            return {"release": doc.get("tag")}
        if kind == "release":
            self._glob("release", doc.get("release"), "release id")
            if doc.get("from_release") is not None:
                raise SignerError("a full release has from_release null")
            return {"release": doc["release"]}
        if kind == "release-daily":
            m = DAILY_RE.match(str(doc["release"]))
            parent = self._known(release=m.group("parent"))
            if not parent:
                raise SignerError(f"the daily release continues {m.group('parent')!r}, which this signer never signed or was seeded with")
            self._check_daily(doc, self._body_of(parent))
            return {"release": doc["release"], "parent": parent["sha256"][:12]}
        if kind == "update":
            e = self._known(sha=doc.get("to_manifest_sha256"))
            if not e or e["id"] != doc.get("to_release"):
                raise SignerError("update.json names a manifest this signer did not sign (to_manifest_sha256 / to_release)")
            return {"release": doc["to_release"]}
        if kind == "package":
            if not self._known(release=doc.get("to_release")):
                raise SignerError(f"package.json goes to {doc.get('to_release')!r}, a release this signer never signed")
            return {"release": doc["to_release"]}
        if kind == "latest":
            e = self._known(release=doc.get("release"))
            if not e or e["sha256"] != doc.get("manifest_sha256"):
                raise SignerError("latest.json names a release or manifest_sha256 this signer did not sign")
            return {"release": doc["release"]}
        if kind == "maptiles":
            if doc.get("format") != 1 or isinstance(doc.get("format"), bool):
                raise SignerError("maptiles release.json format must be 1")
            region = doc.get("region")
            if not isinstance(region, str) or not MAPTILES_REGION_RE.fullmatch(region):
                raise SignerError(f"maptiles region {region!r} is not a valid region slug")
            if "maptiles_regions" in self.cfg.get("ids", {}):
                self._glob("maptiles_regions", region, "maptiles region")
            rel = doc.get("release")
            if not isinstance(rel, str) or not MAPTILES_RELEASE_RE.fullmatch(rel):
                raise SignerError(f"maptiles release {rel!r} is not a valid release id")
            files = doc.get("files")
            if not isinstance(files, dict) or set(files.keys()) != MAPTILES_FILES:
                got = sorted(files.keys()) if isinstance(files, dict) else type(files).__name__
                raise SignerError(f"maptiles files must be exactly {sorted(MAPTILES_FILES)}, got {got}")
            for name, meta in files.items():
                if not isinstance(meta, dict) or set(meta.keys()) != {"sha256", "bytes"}:
                    raise SignerError(f"maptiles file {name!r} must have only sha256 and bytes")
                if not isinstance(meta["sha256"], str) or not SHA_RE.fullmatch(meta["sha256"]):
                    raise SignerError(f"maptiles file {name!r} has an invalid sha256")
                if not isinstance(meta["bytes"], int) or isinstance(meta["bytes"], bool) or meta["bytes"] <= 0:
                    raise SignerError(f"maptiles file {name!r} has invalid bytes")
            return {"release": rel, "region": region}
        raise SignerError(f"unknown kind {kind!r}")

    def _check_daily(self, new: dict, old: dict) -> None:
        """A daily release changes the daily's own text, vector and table files and nothing else of the release it continues,
        except that it may add a file DAILY_ADDED_FILES pins to its bytes, or replace one DAILY_REPLACED_FILES pins from and to its bytes."""
        pre = tuple(self.cfg.get("daily_mutable_prefixes", DAILY_MUTABLE_PREFIXES))
        names = set(self.cfg.get("daily_mutable_files", DAILY_MUTABLE_FILES))
        for k in (set(new) | set(old)) - DAILY_CHANGES:
            if new.get(k) != old.get(k):
                raise SignerError(f"a daily release may not change {k!r}")
        fixed = lambda d: {f["path"]: f for f in d["files"] if not (f["path"].startswith(pre) or f["path"] in names)}  # noqa: E731
        try:
            a, b = fixed(new), fixed(old)
        except (KeyError, TypeError):
            raise SignerError("a daily release's files are not {path, ...} entries")
        added = self.cfg.get("daily_added_files", DAILY_ADDED_FILES)
        for p in [p for p in a if p not in b and isinstance(added, dict) and added.get(p) and a[p].get("sha256") == added[p]]:
            del a[p]                                         # an addition pinned to its bytes (DAILY_ADDED_FILES)
        swaps = self.cfg.get("daily_replaced_files", DAILY_REPLACED_FILES)
        for p in [p for p in a if p in b and isinstance(swaps, dict) and isinstance(swaps.get(p), list) and len(swaps[p]) == 2
                  and b[p].get("sha256") == swaps[p][0] and a[p].get("sha256") == swaps[p][1]]:
            a[p] = b[p]                                      # a replacement pinned to both its old and new bytes (DAILY_REPLACED_FILES)
        if a != b:
            bad = sorted(p for p in set(a) | set(b) if a.get(p) != b.get(p))[:3]
            raise SignerError(f"a daily release changes files outside {list(pre) + sorted(names)}: {bad}")

    # ---- the rate limit: signatures given per role and kind in the last hour, day, and optional 30-day month
    def _rate(self, kind: str, commit: bool) -> None:
        lim = (self.r.get("rate") or {}).get(kind)
        if lim is None:
            lim = KIND_DEFAULT_RATES.get(kind, self.r.get("rate_default", {"hour": 12, "day": 48}))
        import fcntl                                    # Unix only: the signer is, the installers never import this
        p = os.path.join(self.state, "rate.log")
        with open(os.path.join(self.state, "rate.lock"), "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            now = time.time()
            rows = []
            try:
                rows = [x.split() for x in open(p, encoding="utf-8") if x.strip()]
            except OSError:
                pass
            rows = [(float(t), r, k) for t, r, k in rows if now - float(t) < 30 * 86400]
            mine = [t for t, r, k in rows if r == self.role and k == kind]
            over_h = "hour" in lim and len([t for t in mine if now - t < 3600]) >= lim["hour"]
            over_d = "day" in lim and len([t for t in mine if now - t < 86400]) >= lim["day"]
            over_m = "month" in lim and len(mine) >= lim["month"]
            if over_h or over_d or over_m:
                parts = [f"{lim[w]} per {w}" for w in ("hour", "day", "month") if w in lim]
                raise SignerError(f"rate limit for {kind}: {', '.join(parts)}")
            if commit:
                rows.append((now, self.role, kind))
                with open(p, "w", encoding="utf-8") as f:
                    f.writelines(f"{t:.0f} {r} {k}\n" for t, r, k in rows)

    # ---- the key
    def _sign(self, body: bytes) -> bytes:
        keyfile = self.cfg["key"]
        try:
            from cryptography.hazmat.primitives import serialization
            return serialization.load_pem_private_key(open(keyfile, "rb").read(), password=None).sign(body)
        except ImportError:
            pass
        with tempfile.NamedTemporaryFile(dir=self.state) as f:
            f.write(body)
            f.flush()
            r = subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", keyfile, "-in", f.name], capture_output=True)
        if r.returncode or len(r.stdout) != 64:
            raise SignerError("the signer could not sign (openssl failed; see its own stderr)")
        return r.stdout

    def pubhex(self) -> str:
        try:
            from cryptography.hazmat.primitives import serialization
            k = serialization.load_pem_private_key(open(self.cfg["key"], "rb").read(), password=None).public_key()
            return k.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
        except ImportError:
            r = subprocess.run(["openssl", "pkey", "-in", self.cfg["key"], "-pubout", "-outform", "DER"], capture_output=True)
            if r.returncode or len(r.stdout) != 44:
                raise SignerError("cannot read the signer's key")
            return r.stdout[12:].hex()

    # ---- one request
    def handle(self, stdin, stdout) -> int:
        def reply(**kv):
            stdout.write((json.dumps(kv, sort_keys=True) + "\n").encode())
            stdout.flush()
        try:
            raw = stdin.readline(HEADER_MAX + 1)
            if len(raw) > HEADER_MAX or not raw.endswith(b"\n"):
                raise SignerError("header missing or longer than 1024 bytes")
            try:
                h = json.loads(raw)
            except ValueError:
                raise SignerError("header is not JSON")
            if not isinstance(h, dict) or h.get("v") != PROTOCOL:
                raise SignerError("unsupported protocol version")
            if h.get("op") == "pubkey":
                self.log(op="pubkey", decision="ok")
                reply(ok=True, pubkey=self.pubhex())
                return 0
            if h.get("op") != "sign":
                raise SignerError("unknown op")
            n, kind = h.get("bytes"), h.get("kind")
            if not isinstance(n, int) or isinstance(n, bool) or n < 2:
                raise SignerError("bad byte count")
            if n > self.max_bytes:
                raise SignerError(f"{n} bytes exceeds the limit of {self.max_bytes}")
            body = stdin.read(n)
            if len(body) != n or stdin.read(1):
                raise SignerError("the body is not exactly the declared length")
        except SignerError as e:                           # a request that never got to the body is logged too
            try:
                self.log(op="sign", decision="refused", reason=str(e)[:300])
            except SignerError:
                pass
            reply(ok=False, error=str(e))
            return 3
        sha, rel = hashlib.sha256(body).hexdigest(), {}
        try:
            if kind not in KINDS:
                raise SignerError(f"unknown kind {kind!r}")
            real = classify(body)
            if real != kind:
                raise SignerError(f"declared {kind!r} but the body is a {real!r}")
            if kind not in self.r["kinds"]:
                raise SignerError(f"role {self.role!r} may not sign {kind!r}")
            doc = json.loads(body)
            rel = self.check(kind, body, doc)
            self._rate(kind, commit=False)
            self.log(op="sign", kind=kind, bytes=n, sha256=sha, decision="allowed", **rel)   # logged BEFORE the signature leaves
            sig = self._sign(body)
            self._rate(kind, commit=True)
            if kind in ("release", "release-daily"):
                self.record_release(body, "signed")
        except SignerError as e:
            try:
                self.log(op="sign", kind=kind, bytes=n, sha256=sha, decision="refused", reason=str(e)[:300], **rel)
            except SignerError:
                pass
            reply(ok=False, error=str(e))
            return 3
        reply(ok=True, sig=base64.b64encode(sig).decode(), sha256=sha, kind=kind)
        return 0


def cmd_seed(a) -> int:
    """Tell the signer about a release it did not sign (the ones published before it existed). The owner runs this ON the
    signer box: the manifest must come with its .sig, which must verify against the signer's own public key."""
    s = Signer(a.config, a.role)
    for path in a.manifest:
        body = open(path, "rb").read()
        sig = open(path + ".sig", "rb").read()
        if not _verify(s.pubhex(), body, sig):
            print(f"{path}: its .sig does not verify with the signer's key: not seeded", file=sys.stderr)
            return 2
        if classify(body) not in ("release", "release-daily"):
            print(f"{path}: not a release manifest", file=sys.stderr)
            return 2
        e = s.record_release(body, "seed")
        s.log(op="seed", decision="ok", release=e["id"], sha256=e["sha256"])
        print(f"seeded {e['id']} {e['sha256']}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sv = sub.add_parser("serve", help="the ssh forced command: one request on stdin/stdout")
    sv.add_argument("--config", required=True)
    sv.add_argument("--role", required=True)
    sd = sub.add_parser("seed", help="record release manifests signed before this signer existed (run on the signer)")
    sd.add_argument("--config", required=True)
    sd.add_argument("--role", default="attended")
    sd.add_argument("manifest", nargs="+")
    sg = sub.add_parser("sign", help="client: sign stdin with signer:CONF, write the base64 signature to stdout")
    sg.add_argument("--key", required=True)
    sub.add_parser("classify", help="print the kind of the JSON on stdin")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "serve":
            if hasattr(__import__("signal"), "alarm"):
                __import__("signal").alarm(120)
            return Signer(a.config, a.role).handle(sys.stdin.buffer, sys.stdout.buffer)
        if a.cmd == "seed":
            return cmd_seed(a)
        if a.cmd == "sign":
            sys.stdout.write(base64.b64encode(sign_remote(a.key, sys.stdin.buffer.read())).decode() + "\n")
            return 0
        print(classify(sys.stdin.buffer.read()))
        return 0
    except SignerError as e:
        sys.stderr.write(f"release-signer: {e}\n")
        return 3


if __name__ == "__main__":
    sys.exit(main())
