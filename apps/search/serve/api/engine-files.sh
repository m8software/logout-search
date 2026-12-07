#!/usr/bin/env bash
# engine-files.sh: read engine-files.txt (the one list of the engine's files).
#   engine-files.sh list [--runtime]   names, one a line (--runtime leaves out the build-only ones)
#   engine-files.sh stage SRC DEST     copy every listed file and folder from SRC into DEST (a Docker build stage runs this)
# Run from anywhere; the list sits beside this script.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
list="${here}/engine-files.txt"

names() {
    awk -v rt="${1:-}" '/^[[:space:]]*(#|$)/ {next} rt == "--runtime" && $2 == "build" {next} {print $1}' "$list"
}

case "${1:-}" in
list) names "${2:-}" ;;
stage)
    src="${2:?usage: engine-files.sh stage SRC DEST}"; dest="${3:?usage: engine-files.sh stage SRC DEST}"
    mkdir -p "$dest"
    while IFS= read -r f; do
        [[ -e "${src}/${f}" ]] || { echo "engine-files.sh: ${f} is on engine-files.txt but not in ${src}" >&2; exit 1; }
        if [[ "$f" == */ ]]; then mkdir -p "${dest}/${f}"; cp -a "${src}/${f}." "${dest}/${f}"; else cp -a "${src}/${f}" "${dest}/"; fi
    done < <(names)
    ;;
*) echo "usage: engine-files.sh list [--runtime] | stage SRC DEST" >&2; exit 2 ;;
esac
