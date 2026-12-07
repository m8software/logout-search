#!/usr/bin/env bash
# =============================================================================
# publish.sh — the shell entry of `release publish`: publish.py, then its alerts to the heartbeat/ntfy path
# =============================================================================
#   publish.sh run full|daily|lists ...   publish.sh send ...      (arguments: publish.py --help)
# One command for a full release, a daily release and the lists. PY picks the python (numpy is not needed). Alerts the run
# raised (a --no-answers-reason, a skipped compatibility check) are appended as JSON lines to OUT.alerts.jsonl (or
# --alert-file) and sent here through twin/cron-heartbeat.sh when it is beside this tree.
# =============================================================================
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PY:-python3}"
rc=0
"$PY" "$HERE/publish.py" "$@" || rc=$?
# shellcheck source=/dev/null
[[ -r "$HERE/../twin/publish-alerts.sh" ]] && { source "$HERE/../twin/publish-alerts.sh"; publish_forward_alerts_from_args "$@"; }
exit "$rc"
