#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Scenario S2 (large retained set): raise the live set in steps so GC time
# climbs as the heap fills. Retained objects are small (OBJECT_KB, default 1)
# to avoid G1 humongous allocations. Optionally runs a light churn in the
# background so the GC has work to do at every step (CHURN_MB_PER_SEC > 0).
#
# Env: BASE_URL, PROM_URL (optional)
#      STEP_MB (default 64)          MiB retained per step
#      STEPS (default 6)             number of steps
#      OBJECT_KB (default 1)         size of each retained object
#      PAUSE (default 20)            seconds to wait after each step
#      CHURN_MB_PER_SEC (default 100) background garbage rate, 0 disables
# The app rejects totals above its LOAD_MAX_RETAIN_MB cap (HTTP 400).

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh source-path=SCRIPTDIR
. "${SCRIPT_DIR}/lib.sh"
handle_help "${BASH_SOURCE[0]}" "$@"

STEP_MB="${STEP_MB:-64}"
STEPS="${STEPS:-6}"
OBJECT_KB="${OBJECT_KB:-1}"
PAUSE="${PAUSE:-20}"
CHURN_MB_PER_SEC="${CHURN_MB_PER_SEC:-100}"

require_app
for i in $(seq 1 "$STEPS"); do
  log "step ${i}/${STEPS}: retaining ${STEP_MB} MiB"
  post "/load/retain?mb=${STEP_MB}&objectKb=${OBJECT_KB}" >/dev/null
  if [ "$CHURN_MB_PER_SEC" -gt 0 ] && [ "$(status_field churnActive)" != "true" ]; then
    post "/load/churn?mbPerSec=${CHURN_MB_PER_SEC}&seconds=$((PAUSE + 10))" >/dev/null
  fi
  sleep "$PAUSE"
  show_state
done
log "done; run release.sh to drop the retained memory"
