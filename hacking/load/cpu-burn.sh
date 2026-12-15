#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Scenario S7 (CPU request tracking): burn CORES cores for SECONDS_TOTAL
# seconds. The recommender's CPU request should rise towards the observed
# percentile plus headroom, and since the pod has no CPU limit there must be
# no throttling.
#
# Env: BASE_URL, PROM_URL (optional)
#      CORES (default 2)           busy threads
#      SECONDS_TOTAL (default 120) duration
#      SAMPLE_EVERY (default 20)   seconds between status lines

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh source-path=SCRIPTDIR
. "${SCRIPT_DIR}/lib.sh"
handle_help "${BASH_SOURCE[0]}" "$@"

CORES="${CORES:-2}"
SECONDS_TOTAL="${SECONDS_TOTAL:-120}"
SAMPLE_EVERY="${SAMPLE_EVERY:-20}"

require_app
log "burning ${CORES} core(s) for ${SECONDS_TOTAL}s"
post "/load/cpu?cores=${CORES}&seconds=${SECONDS_TOTAL}" >/dev/null
elapsed=0
while [ "$elapsed" -lt "$SECONDS_TOTAL" ]; do
  sleep "$SAMPLE_EVERY"
  elapsed=$((elapsed + SAMPLE_EVERY))
  show_state
done
wait_until_false cpuBurnActive 30 || true
show_state
