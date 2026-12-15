#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Scenario S1/S2 helper (allocation pressure without live set growth):
# generates short-lived garbage at a fixed rate. With a small live set the GC
# stays cheap; with a nearly full heap (see ramp-retain.sh) it explodes.
#
# Env: BASE_URL, PROM_URL (optional)
#      MB_PER_SEC (default 200)   garbage rate
#      SECONDS_TOTAL (default 60) duration
#      SAMPLE_EVERY (default 10)  seconds between status lines

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh source-path=SCRIPTDIR
. "${SCRIPT_DIR}/lib.sh"
handle_help "${BASH_SOURCE[0]}" "$@"

MB_PER_SEC="${MB_PER_SEC:-200}"
SECONDS_TOTAL="${SECONDS_TOTAL:-60}"
SAMPLE_EVERY="${SAMPLE_EVERY:-10}"

require_app
log "churning ${MB_PER_SEC} MiB/s for ${SECONDS_TOTAL}s"
post "/load/churn?mbPerSec=${MB_PER_SEC}&seconds=${SECONDS_TOTAL}" >/dev/null
elapsed=0
while [ "$elapsed" -lt "$SECONDS_TOTAL" ]; do
  sleep "$SAMPLE_EVERY"
  elapsed=$((elapsed + SAMPLE_EVERY))
  show_state
done
wait_until_false churnActive 30 || true
measure_gc_percent 5
show_state
