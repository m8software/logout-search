#!/usr/bin/env bash
# =============================================================================
# data-update-publish.sh — a new data release as a small signed update for installs: a thin caller of `release publish`
# =============================================================================
# Kept for its callers and its command line; the work (preflight, delta, affected answers, package, stage, check, upload) is
# release/publish.py run full, the same command the daily job and the lists use.
#
#   data-update-publish.sh OLD_RELEASE NEW_RELEASE NEW_PUBLISH PREV_STAGE OUT [--store FILE --old-id ID] [--no-answers-reason TEXT]
#       OLD_RELEASE   the previous release, uncompressed (what installs are on)
#       NEW_RELEASE   the new release, uncompressed (assemble.py build --out)
#       NEW_PUBLISH   the same release as assemble.py's publish folder (files/<path>.zst + manifest.json(.sig))
#       PREV_STAGE    the folder `stage` made for OLD (its latest.json chain is kept); "" for the first release of a chain
#       OUT           a NEW folder: OUT/pkg (the package), OUT/stage (what upload sends), OUT/delta, OUT/affected.bin
#       --store/--old-id   the finished-answers store holding OLD's answers and OLD's release id: the package gets affected.bin.
#                     A hop without it is REFUSED unless --no-answers-reason "<text>" (logged and alerted).
#   Environment:
#       KEY      PEM ed25519 private key = the RELEASE key (never printed), or `signer:CONF`
#       REPO     the dataset, ORG/NAME (default logoutsearch/logout-search)
#       CHANNEL  beta or stable (default stable, what this script always did); the upload names it explicitly
#       PY       python; zstd must be on PATH
#       IGNORE   release paths the engine does not read, space separated (default "models/rerank-turbo")
#       UPLOAD=1 sends it (needs TOKEN_FILE, a Hugging Face write token); anything else stops after `check` and the upload plan
# =============================================================================
set -Eeuo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
log() { printf '%s data-update: %s\n' "$(date -u +%H:%M:%SZ)" "$*" >&2; }
die() { log "$*"; exit 1; }
[[ $# -ge 5 ]] || { sed -n '2,25p' "${BASH_SOURCE[0]}"; exit 2; }
OLD="$1"; NEW="$2"; PUB="$3"; PREV="$4"; OUT="$5"; shift 5
extra=()
while [[ $# -gt 0 ]]; do case "$1" in
    --store) extra+=(--store "$2"); shift 2 ;; --old-id) extra+=(--old-id "$2"); shift 2 ;;
    --no-answers-reason) extra+=(--no-answers-reason "$2"); shift 2 ;; *) die "unknown option $1" ;; esac; done
[[ -f "${KEY:-}" || "${KEY:-}" == signer:* ]] || die "KEY must name the release key's PEM file (it is not printed), or signer:CONF to sign on the signer box"
[[ -d "$OLD" && -d "$NEW" && -d "$PUB" ]] || die "OLD_RELEASE, NEW_RELEASE and NEW_PUBLISH must be folders"
[[ -z "$PREV" || -f "$PREV/latest.json" ]] || die "PREV_STAGE has no latest.json"
[[ ! -e "$OUT" ]] || die "$OUT exists: a run never builds on top of another"
command -v zstd >/dev/null || die "no zstd command"
prev=(); [[ -n "$PREV" ]] && prev=(--prev-stage "$PREV")
up=(); [[ "${UPLOAD:-}" == 1 ]] && { [[ -s "${TOKEN_FILE:-}" ]] || die "UPLOAD=1 needs TOKEN_FILE"; up=(--upload --token-file "$TOKEN_FILE"); }
exec bash "$HERE/publish.sh" run full --old "$OLD" --new "$NEW" --pub "$PUB" --out "$OUT" "${prev[@]}" \
    --channel "${CHANNEL:-stable}" --repo "${REPO:-logoutsearch/logout-search}" --key "$KEY" --ignore "${IGNORE:-models/rerank-turbo}" \
    "${extra[@]}" "${up[@]}"
