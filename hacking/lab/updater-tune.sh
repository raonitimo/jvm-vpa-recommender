#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Add (apply) or remove (restore) the lab flags on the VPA updater Deployment
# kube-system/vpa-updater, then wait for the rollout. All kubectl calls go through
# hacking/kctl.sh (local kind cluster only).
#
#   updater-tune.sh apply | restore | show
#
# Lab flags (VPA 1.8.1, names taken from hacking/docs/INFRA-FINDINGS.md):
#   --updater-interval=15s
#       Default 1m. Faster eviction cycles.
#   The in-bounds eviction flags (--in-recommendation-bounds-eviction-lifetime-threshold,
#   --pod-update-threshold) are deliberately NOT set: the recommender forces the current
#   request outside [lowerBound, upperBound] whenever it wants a change, so the stock
#   outside-bounds eviction path is what the scenarios must exercise.
#
# The flags are appended to the container args (whatever the manifest already has is
# kept); `restore` removes exactly these flags. If the updater rejects a flag the new
# pod crash-loops and the rollout wait below fails loudly with the pod logs.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
KCTL="${ROOT}/hacking/kctl.sh"
NS=kube-system
DEPLOY=vpa-updater
LAB_FLAGS=(
  "--updater-interval=15s"
)

action="${1:-}"
case "$action" in
  apply | restore | show) ;;
  *)
    echo "usage: $0 apply|restore|show" >&2
    exit 2
    ;;
esac

current_json="$("$KCTL" -n "$NS" get deploy "$DEPLOY" -o json)"

if [ "$action" = show ]; then
  printf '%s' "$current_json" | python3 -I -c '
import json, sys
d = json.load(sys.stdin)
for c in d["spec"]["template"]["spec"]["containers"]:
    print(c["name"], "command=", c.get("command"), "args=", c.get("args"))
'
  exit 0
fi

# Compute a JSON patch that sets the args of the updater container.
patch="$(
  printf '%s' "$current_json" | python3 -I -c '
import json, sys
action = sys.argv[1]
lab = sys.argv[2:]
names = {f.split("=", 1)[0] for f in lab}
d = json.load(sys.stdin)
containers = d["spec"]["template"]["spec"]["containers"]
idx = next((i for i, c in enumerate(containers) if c["name"] == "updater"), 0)
args = list(containers[idx].get("args") or [])
kept = [a for a in args if a.split("=", 1)[0] not in names]
new = kept + lab if action == "apply" else kept
if new == args:
    print("")
    sys.exit(0)
op = "replace" if "args" in containers[idx] else "add"
print(json.dumps([{"op": op, "path": f"/spec/template/spec/containers/{idx}/args", "value": new}]))
' "$action" "${LAB_FLAGS[@]}"
)"

if [ -z "$patch" ]; then
  echo "vpa-updater: nothing to change for '${action}' (already in the desired state)"
else
  echo "vpa-updater: ${action} lab flags"
  "$KCTL" -n "$NS" patch deploy "$DEPLOY" --type=json -p "$patch"
fi

if ! "$KCTL" -n "$NS" rollout status "deploy/${DEPLOY}" --timeout=120s; then
  echo "ERROR: vpa-updater did not become ready; most likely a flag was rejected. Logs:" >&2
  "$KCTL" -n "$NS" logs "deploy/${DEPLOY}" --tail=30 >&2 || true
  exit 1
fi
if [ "$action" = apply ]; then
  # A rejected flag makes the binary exit immediately: give it a moment, then confirm.
  sleep 8
  ready="$("$KCTL" -n "$NS" get deploy "$DEPLOY" -o jsonpath='{.status.readyReplicas}')"
  if [ "${ready:-0}" != "1" ]; then
    echo "ERROR: vpa-updater is not Ready after applying the lab flags. Logs:" >&2
    "$KCTL" -n "$NS" logs "deploy/${DEPLOY}" --tail=30 >&2 || true
    exit 1
  fi
fi
echo "vpa-updater: OK"
