#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Delete the local kind cluster "vpa-lab" and its repo-local kubeconfig.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
export KUBECONFIG="${ROOT}/hacking/.kubeconfig"
kind delete cluster --name vpa-lab --kubeconfig "${KUBECONFIG}"
rm -f "${KUBECONFIG}"
