#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Scenario S1 (idle app): observe the app without applying any load.
# Records the GC percent a few times so you can confirm it stays near zero
# and that the recommender does not change anything.
#
# Env: BASE_URL (default http://localhost:18080), PROM_URL (optional),
#      SAMPLES (default 6), INTERVAL seconds between samples (default 10)

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh source-path=SCRIPTDIR
. "${SCRIPT_DIR}/lib.sh"
handle_help "${BASH_SOURCE[0]}" "$@"

SAMPLES="${SAMPLES:-6}"
INTERVAL="${INTERVAL:-10}"

require_app
for i in $(seq 1 "$SAMPLES"); do
  log "baseline sample ${i}/${SAMPLES}"
  show_state
  sleep "$INTERVAL"
done
