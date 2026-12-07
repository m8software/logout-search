#!/usr/bin/env bash
# A throwaway server over a COPY of the build database's data folder, for tools/build-tables/export.sh and nothing else:
# the one-time export of the build tables. No release stage uses it any more (release.toml has no bridges).
# Nothing here is the system of record: the copy is replaceable. Point BUILD_PG_DIR at a REFLINK COPY of the pinned folder, never at
# the pinned folder: starting the server chowns and writes there, and the inputs lock would stop verifying.
# Deleted together with export.py when the importers write files (SEARCH-POSTGRES-EXIT.md).
#   pg-up.sh up | down
#   BUILD_PG_DIR     the data folder (the pinned copy, e.g. <inputs root>/pg; no default, so no machine name in the code). Must hold 18/docker
#                    (a Postgres 18 data folder), or nothing is touched.
#   BUILD_PG_IMAGE  the server image (default logout/search-postgres:18.6-pgts1.4.0)
#   BUILD_PG_NAME   the container name (default build-pg; stages join its network with --network container:NAME)
#   DOCKER           docker | podman | "sudo -n docker"
set -euo pipefail
DIR="${BUILD_PG_DIR:-}"; IMG="${BUILD_PG_IMAGE:-logout/search-postgres:18.6-pgts1.4.0}"
NAME="${BUILD_PG_NAME:-build-pg}"; D="${DOCKER:-docker}"
log() { echo "$(date -u +%FT%TZ) build-tables pg: $*"; }
case "${1:-}" in
  up)
    [ -n "$DIR" ] && [ "${DIR:0:1}" = "/" ] && [ -d "$DIR/18/docker" ] && [ -f "$DIR/18/docker/PG_VERSION" ] \
      || { log "refusing: $DIR is not a Postgres 18 data folder (no 18/docker/PG_VERSION)"; exit 2; }
    $D rm -f "$NAME" >/dev/null 2>&1 || true
    rm -f "$DIR/18/docker/postmaster.pid"
    # the server runs as uid 999 in the image; only the data folder's ownership is touched, nothing above it
    chown -R 999:999 "$DIR/18" 2>/dev/null || true
    $D run -d --name "$NAME" --memory 3g --shm-size 1g -v "$DIR:/var/lib/postgresql" "$IMG" \
      postgres -c shared_preload_libraries=pg_textsearch -c shared_buffers=512MB -c autovacuum=off \
      -c max_wal_size=8GB -c work_mem=128MB -c max_parallel_workers_per_gather=4 >/dev/null
    for _ in $(seq 1 100); do
      $D exec "$NAME" pg_isready -U search -d search -h 127.0.0.1 >/dev/null 2>&1 && { log "up ($NAME)"; exit 0; }
      sleep 3
    done
    log "did not become ready"; $D logs --tail 20 "$NAME" || true; exit 1 ;;
  down)
    $D stop -t 120 "$NAME" >/dev/null 2>&1 || true
    $D rm -f "$NAME" >/dev/null 2>&1 || true
    log "down" ;;
  *) echo "usage: pg-up.sh up|down" >&2; exit 2 ;;
esac
