"""SEARCH_IDENT=content: the key of a part by what it read, not by which release it was built under (phase 3, stage A).

A subclass of parts.Parts, in a file of its own because parts.py is hashed whole into the version of the `list` stage (list_build reaches a
function that imports it), and parts_for() in search_api.py is reached by the base and local stages: an edit to either would give those
stored parts a new version on install, which the flag defaults promise not to do. stage_parts.py is in no stage's reach; it calls install()
below, which rebinds parts.Parts (the class parts_for builds) to ContentParts. With SEARCH_IDENT unset it answers exactly as parts.Parts does.

  SEARCH_IDENT=release   (default) the key of every part so far: data enters by the release manifest's sha256.
  SEARCH_IDENT=content   data enters by class (data_classes.py): a file the daily does not change by its own sha256, the files it
                         does change not at all; the release label (SEARCH_RELEASE_ID) is not in the key; FORMAT 3.

"content" is only safe on the builder while the sweep marks stale parts after every hop (twin/pipeline_sweep.py): a part that read a
row the hop changed keeps its key and would be served. Rollback = unset the flag; nothing stored is rewritten."""
from __future__ import annotations

import hashlib
import json
import os

import data_classes
import parts as _parts
import readset

FORMAT_CONTENT = 3                            # the key's layout under SEARCH_IDENT=content (3: the names of global files left the identity)
_IDENT: dict = {}
_SHAS: dict = {}


def _manifest_shas(root: str) -> dict:
    """{relative path: sha256} of the release folder `root` from its manifest.json (read once)."""
    m = os.path.join(root, "manifest.json")
    if m not in _SHAS:
        try:
            doc = json.loads(open(m, "rb").read())
            _SHAS[m] = {e["path"]: e.get("sha256", "") for e in doc.get("files", []) if isinstance(e, dict) and "path" in e}
        except (OSError, ValueError, AttributeError):
            _SHAS[m] = {}
    return _SHAS[m]


def content_identity(path: str):
    """What a path inside a release folder holds, by the class of each file (data_classes.py), or None when the path is in no release
    folder or holds a file the manifest does not list with that size (the caller then falls back to parts.data_identity). The release
    folder itself counts as every file it lists; a file or folder inside it as the files under it. Raises data_classes.UnclassifiedFile."""
    path = os.path.abspath(path)
    try:
        st = os.stat(path)
    except OSError:
        return None
    memo = (path, st.st_size, int(st.st_mtime))
    if memo in _IDENT:
        return _IDENT[memo]
    out = None
    man = _parts._manifest_above(path)
    if man:
        root, _mh, listed = man
        rel = os.path.relpath(path, root)
        ok = True
        if rel == ".":
            rel = ""
        elif os.path.isfile(path):
            ok = listed.get(rel) == st.st_size
        else:
            for d, _ds, fs in os.walk(path):
                for f in fs:
                    ok = ok and listed.get(os.path.relpath(os.path.join(d, f), root)) == os.stat(os.path.join(d, f)).st_size
        if ok:
            out = data_classes.tree_identity(root, _manifest_shas(root), rel)
    _IDENT[memo] = out
    return out


_PLAIN = _parts.Parts


class ContentParts(_PLAIN):
    def ident(self) -> str:
        return "content" if (self.env.get("SEARCH_IDENT") or "release").strip().lower() == "content" else "release"

    def key(self, stage: str, inputs) -> str:
        if self.ident() != "content":
            return super().key(stage, inputs)
        if not getattr(self.store, "honors_stale", False):
            # a content key does not move with the release, so only the sweep's stale marks keep a part from being served after a hop that
            # changed a row it read: a store that does not honour them (SEARCH_READSET off) must not be asked for a part
            raise RuntimeError("SEARCH_IDENT=content needs SEARCH_READSET=1: this store does not honour stale parts")
        i = self.info(stage)
        env = {n: self.env.get(n) for n in i["env"] if n not in data_classes.RELEASE_LABEL_SETTINGS}
        ctx = {n: self.ctx[n].get() for n in i["ctx"] if n in self.ctx}

        def ident(v):
            got = content_identity(v)
            return got if got is not None else _parts.data_identity(v)
        vals = {n: (["data", ident(v)] if v and os.path.exists(v) else v) for n, v in env.items()}
        rt = self.stages[stage].runtime
        return _parts.digest([FORMAT_CONTENT, stage, i["version"], vals, ctx, rt() if rt else None, inputs])


def _put(self, stage, key, body):
    """The card stage keeps its part itself (stage_card.card_stage), not through part_run: the reads of the card_build that made it
    (readset._wrap_card_build) are written beside the part here."""
    ok = _PLAIN.put(self, stage, key, body)
    if ok and stage == "card":
        reads = readset.take("card")
        put = getattr(self.store, "put_part_reads", None)
        if reads is not None and put is not None:
            try:
                put(stage, key, reads)
            except Exception:  # noqa: BLE001
                self.stats["error"] += 1
    return ok


ContentParts.put = _put


# The loop's flags change where a part is kept and what is recorded, never what an answer says, but result_store.fingerprint hashes every SEARCH_*
# setting that is not in NOT_RESULTS, and result_store.py cannot be edited (the stages' reach includes it). So the flags are added to the set here, at
# run time, by whoever computes a fingerprint: the engine (install() below, called from stage_parts.py) and twin/fp_head.py. Without it, turning the
# loop on moves the builder's fingerprint (every stored answer becomes "another engine's") and turning it off moves it back: no rollback.
# SEARCH_SCRIPTURE (2026-12-08) is here for the same reason: the passage card is drawn per request beside the stored answer, and an engine
# given the scripture file must still read the answers a builder without it stored. SEARCH_WORDS (2026-12-14): the same, for word definitions; SEARCH_WORKS, for films and albums; SEARCH_MEDS, for medicine labels.
FP_EXEMPT = ("SEARCH_READSET", "SEARCH_READSET_DEMOTE", "SEARCH_IDENT", "SEARCH_PROVCHECK", "SEARCH_SCRIPTURE", "SEARCH_WORDS", "SEARCH_WORKS", "SEARCH_MEDS",
             # a translation answer is never stored, so where it comes from is not part of a stored result: the
             # service's address on public, the model's and the server's paths on a home install (they differ on every computer)
             "SEARCH_TRANSLATE_URL", "SEARCH_TRANSLATE_MODEL", "SEARCH_TRANSLATE_BIN", "SEARCH_TRANSLATE_TABLE", "SEARCH_TRANSLATE_TIMEOUT_S",
             "SEARCH_TRANSLATE_START_WAIT_S", "SEARCH_TRANSLATE_IDLE_S", "SEARCH_TRANSLATE_START_S")


def exempt_flags_from_fingerprint() -> None:
    try:
        import result_store
    except ImportError:                               # a loader with only some of the engine's modules (a test's): no fingerprint is computed there
        return
    if not set(FP_EXEMPT) <= set(result_store.NOT_RESULTS):
        result_store.NOT_RESULTS = frozenset(result_store.NOT_RESULTS) | frozenset(FP_EXEMPT)


def install() -> None:
    """parts.Parts becomes ContentParts (once). Everything that builds Parts after this gets the subclass."""
    exempt_flags_from_fingerprint()
    if _parts.Parts is _PLAIN:
        _parts.Parts = ContentParts
