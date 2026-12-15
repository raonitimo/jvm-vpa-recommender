#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Scenario S5 (OOMKill from off-heap memory): allocate direct (off-heap)
# buffers so the container working set exceeds its memory limit while the heap
# stays healthy. Expect the kernel to OOMKill the container (exit code 137),
# which the recommender must classify as OOMKilled, not as heap pressure.
#
# The Deployment must allow it: set -XX:MaxDirectMemorySize above the
# remaining headroom, otherwise the JVM throws OutOfMemoryError (direct buffer
# memory) and exits before the kernel kills it.
#
# Env: BASE_URL, PROM_URL (optional)
#      STEP_MB (default 64)    MiB allocated per step
#      STEPS (default 16)      maximum steps (stops early when the app dies)
#      PAUSE (default 3)       seconds between steps
# The app rejects totals above LOAD_MAX_NATIVE_MB (HTTP 400).

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh source-path=SCRIPTDIR
. "${SCRIPT_DIR}/lib.sh"
handle_help "${BASH_SOURCE[0]}" "$@"

STEP_MB="${STEP_MB:-64}"
STEPS="${STEPS:-16}"
PAUSE="${PAUSE:-3}"

require_app
for i in $(seq 1 "$STEPS"); do
  log "step ${i}/${STEPS}: allocating ${STEP_MB} MiB off-heap"
  if ! post "/load/native?mb=${STEP_MB}" >/dev/null; then
    log "request failed: the app was probably killed (check the pod's last state)"
    exit 0
  fi
  sleep "$PAUSE"
  show_state || {
    log "app no longer reachable: OOMKill likely"
    exit 0
  }
done
log "finished without a kill; raise STEPS/STEP_MB or LOAD_MAX_NATIVE_MB, or run release.sh"
