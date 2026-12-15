#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Scenario S3 (release and scale down): drop everything the app retains
# (retained objects, leaked objects, off-heap buffers) and watch the live set
# and GC percent fall. After the recommender's scale-down cooldown it should
# lower the memory request in a small step. Does not stop a running leak.
#
# Env: BASE_URL, PROM_URL (optional)
#      WATCH_SECONDS (default 60)  how long to keep printing state
#      WATCH_EVERY (default 15)    seconds between prints

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh source-path=SCRIPTDIR
. "${SCRIPT_DIR}/lib.sh"
handle_help "${BASH_SOURCE[0]}" "$@"

WATCH_SECONDS="${WATCH_SECONDS:-60}"
WATCH_EVERY="${WATCH_EVERY:-15}"

require_app
log "before release"
show_state
post "/load/release" >/dev/null
elapsed=0
while [ "$elapsed" -lt "$WATCH_SECONDS" ]; do
  sleep "$WATCH_EVERY"
  elapsed=$((elapsed + WATCH_EVERY))
  show_state
done
