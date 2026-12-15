#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Put the lab back on its starting point between runs: release every load, write the
# Deployment's own requests (768Mi / 100m, read from the Deployment) as the VPA recommendation and wait for the updater
# to roll the pods onto it. The recommender keeps running and continues from that value.
# Usage: hacking/e2e/reset.sh
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh source-path=SCRIPTDIR
. "${DIR}/lib.sh"
e2e_init reset 1500
SNAPSHOT_ON_EXIT=0

wait_until "all replicas Ready" 900 pods_healthy || precondition_failed "replicas are not Ready"
release_all_loads
reset_baseline
if wait_until "pods back on the baseline request" 900 pods_match_target; then
  pass "lab reset" "$(pods_memory_report | tr '\n' ';')"
else
  fail "lab reset" "$(pods_memory_report | tr '\n' ';')"
fi
