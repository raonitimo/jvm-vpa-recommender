#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Create the local kind cluster "vpa-lab" (idempotent). Writes ONLY the
# repo-local kubeconfig (<repo>/hacking/.kubeconfig); ~/.kube/config is never touched.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
export KUBECONFIG="${ROOT}/hacking/.kubeconfig"

if kind get clusters 2>/dev/null | grep -qx vpa-lab; then
  echo "cluster vpa-lab already exists; refreshing the repo-local kubeconfig"
  kind export kubeconfig --name vpa-lab --kubeconfig "${KUBECONFIG}"
else
  # The demo app NodePort is published on host port 18080 (what BASE_URL defaults to in
  # hacking/load and hacking/e2e); override with HOST_PORT=<port> if 18080 is taken.
  CONFIG="$(mktemp)"
  trap 'rm -f "${CONFIG}"' EXIT
  sed "s/hostPort: 18080/hostPort: ${HOST_PORT:-18080}/" \
    "${ROOT}/hacking/cluster/kind-config.yaml" > "${CONFIG}"
  kind create cluster --config "${CONFIG}" --kubeconfig "${KUBECONFIG}" --wait 180s
fi
"${ROOT}/hacking/kctl.sh" wait --for=condition=Ready nodes --all --timeout=180s
"${ROOT}/hacking/kctl.sh" get nodes -o wide
