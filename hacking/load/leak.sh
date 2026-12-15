#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Scenario S4 (continuous leak up to maxAllowed): start a controlled leak and
# keep reporting until DURATION seconds pass, then stop it (unless STOP=0).
# The recommender should keep raising memory until maxAllowed, then log
# capped_at_max. A pod that dies from heap exhaustion restarts with a clean heap.
#
# Env: BASE_URL, PROM_URL (optional)
#      MB_PER_MIN (default 60)    leak rate
#      DURATION (default 300)     seconds to observe
#      SAMPLE_EVERY (default 30)  seconds between status lines
#      STOP (default 1)           1 = call /load/leak/stop at the end

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh source-path=SCRIPTDIR
. "${SCRIPT_DIR}/lib.sh"
handle_help "${BASH_SOURCE[0]}" "$@"

MB_PER_MIN="${MB_PER_MIN:-60}"
DURATION="${DURATION:-300}"
SAMPLE_EVERY="${SAMPLE_EVERY:-30}"
STOP="${STOP:-1}"

require_app
log "starting leak at ${MB_PER_MIN} MiB/min for ${DURATION}s"
post "/load/leak?mbPerMin=${MB_PER_MIN}" >/dev/null
trap 'if [ "$STOP" = "1" ]; then post "/load/leak/stop" >/dev/null || true; fi' EXIT
elapsed=0
while [ "$elapsed" -lt "$DURATION" ]; do
  sleep "$SAMPLE_EVERY"
  elapsed=$((elapsed + SAMPLE_EVERY))
  show_state || log "app unreachable (pod restarting?)"
done
