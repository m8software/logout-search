#!/usr/bin/env bash
# Export the build tables: a throwaway Postgres over a REFLINK COPY of the pinned build database folder (never the pinned
# folder: starting the server writes into it and the inputs lock would stop verifying), export.py in an image that has psycopg,
# then the server is stopped. `cp -a --reflink=always <inputs root>/pg <scratch>/pg` first; re-pin <inputs root> afterwards (--exclude "pg/*" once the tables are in) with
# build-tables/ in it (pin_inputs.py pin), and the lock of the next build is that one. Run it on the machine that holds the pinned inputs; it is hours of reads and
# one core of the box, so ask the owner first (CLAUDE.md: heavy jobs).
#
#   BUILD_PG_DIR=<scratch copy of <inputs root>/pg>  OUT=<inputs root>/build-tables  [SEARCH_PAGES_STORE_DIR=<inputs root>/j532/pstore14] \
#     bash apps/search/tools/build-tables/export.sh
#   then: python3 apps/search/build/pin_inputs.py pin <inputs root> --out <lock>   (the tables are an input like the rest)
#
#   IMAGE   an image with python and psycopg (the engine image logout/search-api:1 no longer has psycopg since: use the
#           builder image, build/Dockerfile.release, or the search-postgres image the server runs from; default below is a placeholder)
#   DOCKER  docker | podman | "sudo -n docker"
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SEARCH="$(cd "$HERE/../.." && pwd)"
: "${BUILD_PG_DIR:?set BUILD_PG_DIR: the pinned copy of the build database data folder}"
: "${OUT:?set OUT: the folder the tables are written to (it must not already hold a build-tables set you want to keep)}"
IMAGE="${IMAGE:-logout/search-api:1}"; D="${DOCKER:-docker}"; NAME="${BUILD_PG_NAME:-build-pg}"
export BUILD_PG_DIR BUILD_PG_NAME="$NAME" DOCKER="$D"
mkdir -p "$OUT"
bash "$HERE/pg-up.sh" up
trap 'bash "$HERE/pg-up.sh" down' EXIT
store=()
[[ -z "${SEARCH_PAGES_STORE_DIR:-}" ]] || store=(-e SEARCH_PAGES_STORE=/pages -v "$SEARCH_PAGES_STORE_DIR:/pages:ro")
$D run --rm --network "container:$NAME" --memory 6g -w /code/tools/build-tables \
    -v "$SEARCH:/code:ro" -v "$OUT:/out" "${store[@]}" \
    -e PG_DSN="host=127.0.0.1 dbname=search user=search" -e PG_SEARCH_DSN="host=127.0.0.1 dbname=search user=search" \
    -e PGHOST=127.0.0.1 -e PGDATABASE=search -e PGUSER=search \
    -e PHRASES_SQL=/code/serve/phrases.sql -e NO_PAGE_TEXT_CHECK=/code/serve/no-page-text-check.sql -e PYTHONDONTWRITEBYTECODE=1 \
    "$IMAGE" python /code/tools/build-tables/export.py /out "$@"
