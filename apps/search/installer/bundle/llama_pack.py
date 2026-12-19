#!/usr/bin/env python3
"""Pack llama.cpp's server for the program download (#850, translation answers): the server, its libraries, llama.cpp's
LICENSE and one file with the licences of the code it carries from others (vendor/, licenses/). bundle.yml builds the server
from source at the commit pinned there, runs this, and points build.py at the result with LOGOUT_LLAMA_DIR.

    python llama_pack.py SRC BIN OUT
SRC: the llama.cpp checkout. BIN: the folder the build wrote llama-server(.exe) and its libraries to. OUT: made fresh.
Standard library only (it runs on the Windows runner too).
"""
import os
import shutil
import sys

EXE = "llama-server.exe" if os.name == "nt" else "llama-server"
LIB = (".dll",) if os.name == "nt" else (".so",)


def is_lib(name: str) -> bool:
    return name.endswith(LIB) or ".so." in name


def third_party(src: str) -> str:
    """Every licence text llama.cpp keeps beside the code it vendors, and the blocks of the headers that carry theirs inline."""
    parts = []
    for root in ("licenses", "vendor"):
        top = os.path.join(src, root)
        for d, dirs, fs in sorted(os.walk(top)):
            dirs.sort()
            for f in sorted(fs):
                if f.upper().startswith("LICENSE") or f.upper().startswith("COPYING"):
                    p = os.path.join(d, f)
                    with open(p, encoding="utf-8", errors="replace") as fh:
                        parts.append(f"==== {os.path.relpath(p, src).replace(os.sep, '/')}\n\n{fh.read().strip()}\n")
    inline = {"vendor/sheredom/subprocess.h": ("This is free and unencumbered", "unlicense.org"),
              "vendor/miniaudio/miniaudio.h": ("This software is available as a choice of the following licenses", None),
              "vendor/hash/sha1/sha1.c": ("100% Public Domain", None),
              "vendor/nlohmann/json.hpp": ("Licensed under the MIT License", None)}
    for rel, (start, end) in inline.items():
        p = os.path.join(src, *rel.split("/"))
        if not os.path.isfile(p):
            continue
        with open(p, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        i = text.find(start)
        if i < 0:
            continue
        j = text.find(end, i) + len(end) if end and text.find(end, i) > 0 else min(len(text), i + 3000)
        parts.append(f"==== {rel} (the licence in the file)\n\n{text[i:j].strip()}\n")
    if not parts:
        raise SystemExit(f"llama_pack: no licence texts under {src}/licenses or {src}/vendor")
    return "The code llama.cpp's server carries from others, and its licences.\n\n" + "\n".join(parts)


def main(argv) -> int:
    if len(argv) != 4:
        print(__doc__, file=sys.stderr)
        return 2
    src, bin_dir, out = argv[1:]
    if not os.path.isfile(os.path.join(bin_dir, EXE)):
        raise SystemExit(f"llama_pack: {bin_dir} holds no {EXE}")
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(out)
    n = 0
    for f in sorted(os.listdir(bin_dir)):
        p = os.path.join(bin_dir, f)
        if f == EXE or is_lib(f):
            if os.path.islink(p):
                os.symlink(os.readlink(p), os.path.join(out, f))
            else:
                shutil.copy2(p, os.path.join(out, f))
            n += 1
    shutil.copyfile(os.path.join(src, "LICENSE"), os.path.join(out, "LICENSE"))
    extra = []                                           # licences a published build carries beside its libraries (LLVM's OpenMP, Windows)
    for f in sorted(os.listdir(bin_dir)):
        if f.upper().startswith("LICENSE") and os.path.isfile(os.path.join(bin_dir, f)):
            with open(os.path.join(bin_dir, f), encoding="utf-8", errors="replace") as fh:
                extra.append(f"==== {f} (with the build)\n\n{fh.read().strip()}\n")
    with open(os.path.join(out, "LICENSE-llama.cpp-third-party"), "w", encoding="utf-8", newline="\n") as f:
        f.write(third_party(src) + ("\n" + "\n".join(extra) if extra else ""))
    print(f"llama_pack: {n} files -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
